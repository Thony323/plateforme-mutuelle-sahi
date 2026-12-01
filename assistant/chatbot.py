from datetime import date
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Literal

# ---------------------------------------------------------
# 0. Racine du projet & .env
# ---------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
  sys.path.append(str(PROJECT_ROOT))

try:
  from dotenv import load_dotenv

  env_path = PROJECT_ROOT / ".env"
  if env_path.exists():
    load_dotenv(dotenv_path=env_path, override=False)
  else:
    load_dotenv(override=False)
except ImportError:
  pass

from database.connection import get_engine
import pandas as pd
from pydantic import BaseModel, Field
from sqlalchemy import text
import streamlit as st

st.set_page_config(
    page_title="Assistant Intelligent - Mutuelle SAHI",
    page_icon="🤖",
    layout="wide",
)

st.title("🤖 Assistant Intelligent & Analytique (Mutuelle SAHI)")
st.caption(
    "Posez vos questions sur les données de la Mutuelle SAHI. Réponses"
    " calculées directement sur PostgreSQL."
)

# Animation discrète pendant la génération de la réponse
st.markdown(
    """
    <style>
    @keyframes sahiPulse {
      0%, 100% { opacity: 0.45; transform: translateY(0px); }
      50% { opacity: 1; transform: translateY(-2px); }
    }
    .sahi-loader {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 0.95rem;
      color: #4b5563;
      padding: 4px 0;
    }
    .sahi-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background-color: #2563eb;
      animation: sahiPulse 1.1s infinite ease-in-out;
    }
    .sahi-dot:nth-child(2) { animation-delay: 0.2s; }
    .sahi-dot:nth-child(3) { animation-delay: 0.4s; }
    </style>
    """,
    unsafe_allow_html=True,
)


def get_cfg(name: str, default=None):
  """Lit une configuration depuis l'environnement (.env en local) puis st.secrets (web)."""
  val = os.getenv(name)
  if val is not None and str(val).strip() != "":
    return str(val).strip()
  try:
    if name in st.secrets:
      s_val = st.secrets[name]
      if s_val is not None and str(s_val).strip() != "":
        return str(s_val).strip()
  except Exception:
    pass
  return default


# ---------------------------------------------------------
# 1. Réglages
# ---------------------------------------------------------
MAX_STEPS = 6          # étapes max de l'agent (requêtes / recherches de valeurs)
MAX_ROWS = 500         # lignes max renvoyées par une requête
PREVIEW_ROWS = 40      # lignes max renvoyées au LLM pour rédiger la réponse
MAX_HINT_VALUES = 40   # une colonne texte avec <= 40 valeurs distinctes est listée au LLM
HIDDEN_COLS = {"nom", "prenom", "telephone"}  # jamais listées comme exemples au LLM

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

# Modèle Gemini actif : uniquement gemini-3.5-flash-lite par défaut
# (modifiable via GEMINI_MODEL dans le .env ou st.secrets si besoin).
GEMINI_MODELS = [get_cfg("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL]

LLM_PROVIDER = (get_cfg("LLM_PROVIDER") or "gemini").lower()

# ---------------------------------------------------------
# 2. Instructions, schéma & règles métier
# ---------------------------------------------------------
AGENT_INSTRUCTIONS = """
Tu es l'assistant data de la Mutuelle SAHI (Madagascar) et un expert SQL PostgreSQL.
Tu réponds à N'IMPORTE QUELLE question portant sur les données de la base ci-dessous,
en explorant la base par étapes si nécessaire.

À CHAQUE TOUR, réponds par UN SEUL objet JSON, sans texte autour ni ```, avec les champs
"action", "sql", "table", "colonne", "motif", "reponse" (laisse vide ceux qui ne servent pas) :
  - action = "sql"      : renseigne "sql" (SELECT/WITH). Tu reçois ensuite le résultat.
  - action = "chercher" : renseigne "table", "colonne", "motif". Tu reçois la liste des valeurs
                          réelles de cette colonne contenant le motif (pour trouver l'orthographe
                          exacte d'une zone, d'un prestataire, d'une pathologie, d'un nom...).
  - action = "reponse"  : renseigne "reponse" (texte final) quand tu as tout ce qu'il faut.

Règles de démarche :
- Chaque chiffre de la réponse finale doit provenir d'un résultat SQL reçu. Jamais de mémoire,
  jamais d'estimation, jamais de calcul « de tête » sur des lignes : calcule en SQL.
- Question complexe : décompose-la en plusieurs requêtes simples.
- Si un filtre texte renvoie 0 ligne, utilise "chercher" pour trouver la valeur exacte avant
  de conclure. Si c'est vraiment vide, dis-le.
- Question ambiguë : prends l'interprétation la plus raisonnable et indique-la dans la réponse.
  Ne pose une question que si c'est impossible autrement.
- Si la question dépasse les données (prévisions, causes, opinions) : donne ce que montrent les
  données et dis clairement ce qu'elles ne permettent pas de conclure.
- Réponse finale : en français, précise et concise, montants en Ariary (Ar) avec séparateurs
  de milliers, sans parler de JSON ni de requêtes techniques.
- N'affiche nom, prenom, telephone que si l'utilisateur le demande explicitement.
"""

DB_SCHEMA_AND_RULES = """
Tables disponibles dans la base PostgreSQL (schéma public) :
- dim_contrat(federation, ong, branch, zone, communaute, produit, contrat, code_annexe, nom, prenom, telephone,
  date_de_debut_premier_contrat, date_de_debut_contrat_actuel, date_de_fin_contrat_actuel, duree_du_contrat,
  date_d_adhesion, montant_total_de_cotisation_a_collecter_sur_ce_contrat, montant_du_pret,
  montant_droit_d_adhesion_sur_ce_contrat_et_cout_d_edition_des_c,
  montant_total_collecte_sur_ce_contrat_sans_carte_et_sans_droit_,
  montant_total_rembourse_sur_ce_contrat, date_du_dernier_remboursement, date_de_saisie, saisit_par)
- dim_membre(federation, ong, branch, zone, communaute, produit, contrat, code_annexe, code_membre, sexe,
  date_de_naissance, nom, prenom, type_de_membre, date_de_debut_premier_contrat, date_de_debut_dd_mm_yyyy,
  date_de_fin_dd_mm_yyyy, montant_total_rembourse_sur_ce_contrat_pour_cette_personne,
  nombre_de_sinistres_rembourses_sur_ce_contrat_pour_cette_person, cle_membre_contrat)
- dim_contrat_membre(federation, ong, branche, zone, communaute, produit, contrat, code_membre, mois, annee, cle_membre_contrat)
- fact_cotisation(federation, ong, branch, zone, communaute, produit, code_annexe, contrat,
  montant_cotisation_payee, moiscouvertversement, daterecucotisation, part_frais_de_fct, enretard)
- fact_recette(federation, ong, branch, zone, communaute, produit, code_annexe, contrat,
  typerecette, montantrecette, daterecu, part_frais_de_fct, enretard, date_de_saisie, code_recu, saisit_par)
- fact_sinistre(federation, ong, branch, zone, communaute, sinistre, produit, contrat, code_annexe, code_membre,
  date_de_naissance, sexe, nom, prenom, date_d_admission, dernier_remboursement_pour_ce_sinistre, reasoncharge,
  type_de_prise_en_charge, groupe_de_pathologie, probleme_diagnostique, categorie, categorie_prestataire_de_sante,
  prestataire_de_sante, public_prive, type_de_remboursement, montant_des_soins, montant_rembourse, cle_membre_contrat)
- fact_recu_sinistre(federation, ong, branch, zone, communaute, numero_de_piece_comptable, sinistre, recu,
  produit, contrat, code_annexe, code_membre, date_de_naissance, sexe, date_de_remboursement, type_de_depense,
  date_du_recu, nom, prenom, date_d_admission, type_de_prise_en_charge, montant_restant_a_charge,
  groupe_de_pathologie, probleme_diagnostique, categorie, categorie_prestataire_de_sante, prestataire_de_sante,
  public_prive, montant_des_soins, montant_rembourse, reasoncharge, saisit_par, type_de_remboursement,
  cle_membre_contrat)

Structure : dim_contrat = 1 ligne par contrat ; dim_membre = 1 ligne par membre et contrat ;
fact_sinistre = 1 ligne par sinistre ; fact_recu_sinistre = 1 ligne par reçu de soins (plusieurs reçus
possibles par sinistre : ne jamais additionner fact_sinistre et fact_recu_sinistre ensemble).

Règles strictes :
1. Uniquement des requêtes SELECT ou WITH ... SELECT, une seule requête, sans point-virgule final.
2. Utilise ILIKE '%valeur%' pour filtrer les colonnes textuelles quand la valeur exacte n'est pas listée
   plus bas (zone, communaute, groupe_de_pathologie, prestataire_de_sante, nom, prenom...).
3. Utilise COALESCE(SUM(...), 0) pour les sommes et NULLIF(..., 0) pour éviter toute division par zéro.
4. Si une colonne texte contient des valeurs non numériques (ex: 'NON_RENSEIGNE'), filtre ou convertis
   prudemment avant de calculer.
5. Noms proches : 'branch' dans la majorité des tables, mais 'branche' dans dim_contrat_membre.
6. Jointures : cast explicitement les clés si les types diffèrent (ex: a.contrat::text = b.contrat::text ;
   dim_contrat_membre.contrat est un bigint). fact_cotisation.enretard est un booléen, fact_recette.enretard
   est du texte.
7. Les colonnes de date sont de type timestamp : utilise EXTRACT(YEAR/MONTH FROM col) ou DATE_TRUNC('month', col).
   Pour « ce mois-ci », « cette année », « le mois dernier », base-toi sur la date du jour donnée plus bas.
8. Préfère les agrégations (COUNT, SUM, AVG, GROUP BY) aux listes brutes. Pour un listing détaillé,
   ajoute ORDER BY et LIMIT 200.
"""


class AgentStep(BaseModel):
  action: Literal["sql", "chercher", "reponse"] = Field(
      description="sql, chercher ou reponse"
  )
  sql: str = Field(description="Requête SELECT/WITH si action=sql, sinon chaîne vide")
  table: str = Field(description="Table si action=chercher, sinon chaîne vide")
  colonne: str = Field(description="Colonne si action=chercher, sinon chaîne vide")
  motif: str = Field(description="Texte cherché si action=chercher, sinon chaîne vide")
  reponse: str = Field(description="Réponse finale si action=reponse, sinon chaîne vide")


# ---------------------------------------------------------
# 3. Base de données & clients LLM
# ---------------------------------------------------------
@st.cache_resource
def get_db_engine():
  return get_engine()


engine = get_db_engine()

GEMINI_TIMEOUT_MS = 15_000
GEMINI_TOTAL_BUDGET_S = 35


def log(msg: str):
  print(f"[SAHI] {msg}", file=sys.stderr, flush=True)


@st.cache_resource
def get_gemini_client():
  api_key = get_cfg("GEMINI_API_KEY")
  if not api_key:
    return None
  from google import genai
  from google.genai import types

  return genai.Client(
      api_key=api_key,
      http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
  )


@st.cache_resource
def get_anthropic_client():
  api_key = get_cfg("ANTHROPIC_API_KEY")
  if not api_key:
    return None
  import anthropic

  return anthropic.Anthropic(api_key=api_key, timeout=60.0)


def llm_is_configured() -> bool:
  if LLM_PROVIDER == "anthropic":
    return get_anthropic_client() is not None
  return get_gemini_client() is not None


def active_gemini_model() -> str:
  return GEMINI_MODELS[0] if GEMINI_MODELS else DEFAULT_GEMINI_MODEL


def gemini_config(
    model_name: str, system, use_thinking: bool = True, structured: bool = True
):
  """Configuration rapide et factuelle pour gemini-3.5-flash-lite."""
  from google.genai import types

  kwargs = {"temperature": 0.1}
  if use_thinking:
    try:
      kwargs["thinking_config"] = (
          types.ThinkingConfig(thinking_budget=0)
          if "2.5" in model_name
          else types.ThinkingConfig(thinking_level="low")
      )
    except Exception:
      pass
  if structured:
    kwargs["response_mime_type"] = "application/json"
    kwargs["response_schema"] = AgentStep
  return types.GenerateContentConfig(system_instruction=system, **kwargs)


def call_gemini(system: str, messages: list[dict], notify=None) -> str:
  from google.genai import types

  client = get_gemini_client()
  model_name = active_gemini_model()
  contents = [
      types.Content(
          role="user" if m["role"] == "user" else "model",
          parts=[types.Part(text=m["content"])],
      )
      for m in messages
  ]

  last_exc = None
  use_thinking = True
  deadline = time.time() + GEMINI_TOTAL_BUDGET_S

  for attempt in range(2):
    if time.time() > deadline:
      break
    t0 = time.time()
    try:
      resp = client.models.generate_content(
          model=model_name,
          contents=contents,
          config=gemini_config(model_name, system, use_thinking=use_thinking),
      )
      if not resp.text:
        raise RuntimeError("Réponse vide de Gemini (contenu bloqué ?).")
      log(f"{model_name} OK en {time.time() - t0:.1f}s")
      return resp.text
    except Exception as exc:
      last_exc = exc
      err = str(exc)
      low = err.lower()
      log(
          f"{model_name} essai {attempt + 1} : échec après"
          f" {time.time() - t0:.1f}s : {err[:300]}"
      )
      if use_thinking and "thinking" in low:
        use_thinking = False
        continue
      if attempt == 0 and any(
          k in low
          for k in (
              "503",
              "unavailable",
              "504",
              "deadline",
              "timed out",
              "timeout",
              "429",
          )
      ):
        time.sleep(0.6)
        continue
      break

  raise last_exc if last_exc else RuntimeError(f"{model_name} indisponible.")


def call_anthropic(system: str, messages: list[dict]) -> str:
  resp = get_anthropic_client().messages.create(
      model=get_cfg("LLM_MODEL", "claude-sonnet-4-6"),
      max_tokens=2000,
      system=system,
      messages=messages,
  )
  return resp.content[0].text


def call_llm(system: str, messages: list[dict], notify=None) -> str:
  if LLM_PROVIDER == "anthropic":
    return call_anthropic(system, messages)
  return call_gemini(system, messages, notify=notify)


def parse_step(raw: str) -> dict:
  """Lit la réponse du LLM, même avec ``` ou du texte autour."""
  raw = re.sub(r"```(?:json)?", "", raw or "").strip()
  start, end = raw.find("{"), raw.rfind("}")
  try:
    data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
      raise ValueError
  except Exception:
    return {"action": "reponse", "reponse": raw}
  if not data.get("action"):
    data["action"] = "sql" if data.get("sql") else "reponse"
  return data


# ---------------------------------------------------------
# 4. Contexte automatique : valeurs réelles & périodes couvertes
# ---------------------------------------------------------
DATE_HINTS = [
    ("fact_cotisation", "daterecucotisation"),
    ("fact_recette", "daterecu"),
    ("fact_sinistre", "date_d_admission"),
    ("fact_recu_sinistre", "date_du_recu"),
    ("fact_recu_sinistre", "date_de_remboursement"),
    ("dim_contrat", "date_de_debut_contrat_actuel"),
]


@st.cache_data(ttl=3600, show_spinner=False)
def get_value_hints() -> str:
  """Valeurs possibles des colonnes catégorielles + périodes : évite les filtres inventés."""
  lines_vals, lines_dates = [], []
  try:
    with engine.connect() as conn:
      cols = conn.execute(
          text(
              "SELECT table_name, column_name FROM information_schema.columns "
              "WHERE table_schema='public' AND data_type='text' "
              "ORDER BY table_name, ordinal_position"
          )
      ).all()
      values: dict[str, set] = {}
      high: set[str] = set()
      for table, col in cols:
        if col in HIDDEN_COLS:
          continue
        try:
          vals = (
              conn.execute(
                  text(
                      f'SELECT DISTINCT "{col}" FROM public."{table}" '
                      f'WHERE "{col}" IS NOT NULL LIMIT {MAX_HINT_VALUES + 1}'
                  )
              )
              .scalars()
              .all()
          )
        except Exception:
          conn.rollback()
          continue
        if len(vals) > MAX_HINT_VALUES:
          high.add(col)
        else:
          values.setdefault(col, set()).update(str(v)[:60] for v in vals)
      for col, vals in values.items():
        if col not in high and vals:
          lines_vals.append(f"- {col} : " + " | ".join(sorted(vals)))

      for table, col in DATE_HINTS:
        try:
          mn, mx = conn.execute(
              text(f'SELECT MIN("{col}"), MAX("{col}") FROM public."{table}"')
          ).one()
        except Exception:
          conn.rollback()
          continue
        if mn is not None:
          lines_dates.append(f"- {table}.{col} : de {mn:%Y-%m-%d} à {mx:%Y-%m-%d}")
  except Exception:
    return ""

  out = ""
  if lines_vals:
    out += (
        "\nVALEURS RÉELLES des colonnes catégorielles (utilise-les exactement ;"
        " pour les autres colonnes texte, ILIKE ou action 'chercher') :\n"
        + "\n".join(lines_vals)
        + "\n"
    )
  if lines_dates:
    out += "\nPÉRIODES COUVERTES PAR LES DONNÉES :\n" + "\n".join(lines_dates) + "\n"
  return out


def build_system_prompt() -> str:
  return (
      AGENT_INSTRUCTIONS
      + DB_SCHEMA_AND_RULES
      + get_value_hints()
      + f"\nDate du jour : {date.today():%Y-%m-%d}\n"
  )


# ---------------------------------------------------------
# 5. Sécurité & exécution SQL en lecture seule
# ---------------------------------------------------------
FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|COPY|CALL|"
    r"EXECUTE|VACUUM|PG_SLEEP|PG_READ_FILE|LO_IMPORT|DBLINK|SET_CONFIG)\b",
    re.IGNORECASE,
)


def sanitize_and_prepare_sql(raw_sql: str) -> str:
  sql = (raw_sql or "").strip()
  sql = re.sub(r"^```(?:sql)?\s*", "", sql, flags=re.IGNORECASE)
  sql = re.sub(r"\s*```$", "", sql).strip()
  sql = sql.rstrip(";").strip()

  masked = re.sub(r"'(?:[^']|'')*'", "''", sql)

  if not re.match(r"^(SELECT|WITH)\b", masked, flags=re.IGNORECASE):
    raise ValueError("Seules les requêtes de lecture (SELECT / WITH) sont autorisées.")
  if ";" in masked:
    raise ValueError("Une seule requête à la fois est autorisée.")
  if FORBIDDEN_SQL.search(masked):
    raise ValueError("Opération SQL non autorisée détectée.")
  return sql


def run_readonly_query(sql_query: str) -> pd.DataFrame:
  with engine.connect() as conn:
    with conn.begin():
      conn.execute(text("SET TRANSACTION READ ONLY"))
      conn.execute(text("SET LOCAL statement_timeout = '20s'"))
      wrapped = f"SELECT * FROM (\n{sql_query}\n) AS q LIMIT {MAX_ROWS}"
      return pd.read_sql(text(wrapped), conn)


def search_values(table: str, column: str, pattern: str) -> str:
  """Valeurs réelles d'une colonne contenant le motif (identifiants validés)."""
  if not (
      re.fullmatch(r"[a-z0-9_]+", table or "")
      and re.fullmatch(r"[a-z0-9_]+", column or "")
  ):
    return "Table ou colonne invalide."
  with engine.connect() as conn:
    exists = conn.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=:t AND column_name=:c"
        ),
        {"t": table, "c": column},
    ).first()
    if not exists:
      return "Cette table/colonne n'existe pas."
    rows = conn.execute(
        text(
            f'SELECT "{column}", COUNT(*) AS n FROM public."{table}" '
            f'WHERE "{column}"::text ILIKE :p GROUP BY 1 ORDER BY n DESC LIMIT 30'
        ),
        {"p": f"%{pattern}%"},
    ).all()
  if not rows:
    return "Aucune valeur trouvée."
  return "\n".join(f"{v} ({n} lignes)" for v, n in rows)


# ---------------------------------------------------------
# 6. Agent : question -> (requêtes / recherches)* -> réponse
# ---------------------------------------------------------
def build_history(history: list[dict], limit: int = 6) -> list[dict]:
  """Derniers échanges, avec le SQL précédent pour les questions de suivi."""
  msgs = []
  for m in history[-limit:]:
    content = str(m["content"])[:600]
    if m["role"] == "assistant" and m.get("sql"):
      content += f"\n(SQL exécuté : {str(m['sql'])[:800]})"
    msgs.append({"role": m["role"], "content": content})
  while msgs and msgs[0]["role"] != "user":
    msgs.pop(0)
  return msgs


def ask_database(question: str, history: list[dict], status_box=None) -> dict:
  if not llm_is_configured():
    if LLM_PROVIDER == "anthropic":
      msg = "⚠️ **ANTHROPIC_API_KEY** introuvable dans `.env` ou `.streamlit/secrets.toml`."
    else:
      msg = (
          "⚠️ Clé **GEMINI_API_KEY** introuvable. Vérifiez votre fichier `.env`"
          " ou les secrets de l'application."
      )
    return {"answer": msg, "sql": None, "df": None}

  system = build_system_prompt()
  msgs = build_history(history) + [{"role": "user", "content": question}]
  last_sql, last_df = None, None

  for _ in range(MAX_STEPS):
    try:
      raw = call_llm(system, msgs, notify=None)
    except Exception as api_exc:
      return {"answer": f"❌ Erreur API : `{api_exc}`", "sql": last_sql, "df": last_df}

    data = parse_step(raw)
    action = data.get("action")

    if action == "sql" and str(data.get("sql", "")).strip():
      try:
        prepared = sanitize_and_prepare_sql(data["sql"])
        last_sql = prepared
        df = run_readonly_query(prepared)
        last_df = df
        note = (
            " (tronqué : ajoute un filtre ou une agrégation)"
            if len(df) >= MAX_ROWS
            else ""
        )
        if df.empty:
          obs = "Résultat : 0 ligne."
        else:
          obs = (
              f"Résultat : {len(df)} ligne(s){note}.\n"
              + df.head(PREVIEW_ROWS).to_csv(index=False)
          )
      except Exception as exc:
        last_sql = str(data.get("sql"))
        obs = f"La requête a échoué : {exc}\nCorrige-la."
    elif action == "chercher":
      try:
        obs = "Valeurs trouvées :\n" + search_values(
            str(data.get("table", "")),
            str(data.get("colonne", "")),
            str(data.get("motif", "")),
        )
      except Exception as exc:
        obs = f"Erreur : {exc}"
    else:
      answer = str(data.get("reponse") or "").strip()
      if not answer:
        answer = (
            "Voici les résultats extraits de la base de données."
            if last_df is not None
            else "Je n'ai pas pu formuler de réponse. Pouvez-vous reformuler ?"
        )
      return {"answer": answer, "sql": last_sql, "df": last_df}

    msgs += [
        {"role": "assistant", "content": raw},
        {"role": "user", "content": obs},
    ]

  return {
      "answer": (
          "Je n'ai pas réussi à répondre complètement en quelques étapes. Pouvez-vous"
          " préciser ou découper votre question ?"
      ),
      "sql": last_sql,
      "df": last_df,
  }


# ---------------------------------------------------------
# 6 bis. Diagnostic (bouton dans la barre latérale)
# ---------------------------------------------------------
def run_diagnostic():
  t0 = time.time()
  try:
    with engine.connect() as conn:
      conn.execute(text("SELECT 1"))
    st.success(f"PostgreSQL / Neon : OK ({time.time() - t0:.1f}s)")
  except Exception as exc:
    st.error(f"PostgreSQL / Neon : {exc}")

  if not llm_is_configured():
    st.error("Clé API introuvable (voir .env / secrets.toml).")
    return
  if LLM_PROVIDER == "anthropic":
    t0 = time.time()
    try:
      get_anthropic_client().messages.create(
          model=get_cfg("LLM_MODEL", "claude-sonnet-4-6"),
          max_tokens=20,
          messages=[{"role": "user", "content": "Réponds : OK"}],
      )
      st.success(f"Claude : OK ({time.time() - t0:.1f}s)")
    except Exception as exc:
      st.error(f"Claude : {str(exc)[:300]}")
    return

  model_name = active_gemini_model()
  t0 = time.time()
  try:
    get_gemini_client().models.generate_content(
        model=model_name,
        contents="Réponds uniquement : OK",
        config=gemini_config(model_name, None, True, structured=False),
    )
    dt = time.time() - t0
    st.success(f"{model_name} : OK ({dt:.1f}s)")
    st.info(f"Le chatbot utilise : **{model_name}**")
  except Exception as exc:
    st.error(f"{model_name} : {str(exc)[:300]} ({time.time() - t0:.1f}s)")


# ---------------------------------------------------------
# 7. Interface Streamlit
# ---------------------------------------------------------
st.sidebar.header("💡 Exemples de questions")
examples = [
    "Quel est le montant total des cotisations payées en mai 2026 ?",
    "Combien avons-nous dépensé en sinistres en juillet 2026 ?",
    "Quels sont les 5 groupes de pathologies avec le plus de remboursements ?",
    "Quelle zone présente le plus de sinistres et quel montant remboursé ?",
    "Quelle est la part des cotisations en retard par branche ?",
    "Combien de membres par sexe et par produit ?",
]

selected_example = None
for idx, ex in enumerate(examples):
  if st.sidebar.button(ex, key=f"ex_{idx}", use_container_width=True):
    selected_example = ex

if st.sidebar.button("🔧 Tester les connexions", use_container_width=True):
  with st.sidebar:
    run_diagnostic()

if st.sidebar.button("🗑️ Effacer la conversation", use_container_width=True):
  st.session_state.messages = []
  st.rerun()

if "messages" not in st.session_state or not st.session_state.messages:
  st.session_state.messages = [{
      "role": "assistant",
      "content": (
          "Bonjour ! Posez vos questions sur les contrats, membres,"
          " cotisations, recettes ou sinistres de la Mutuelle SAHI."
      ),
      "sql": None,
      "df": None,
  }]

for msg in st.session_state.messages:
  with st.chat_message(msg["role"]):
    st.markdown(msg["content"])

typed_input = st.chat_input("Posez votre question sur la base SAHI...")
user_question = typed_input or selected_example

if user_question:
  previous_messages = list(st.session_state.messages)

  st.session_state.messages.append({
      "role": "user",
      "content": user_question,
      "sql": None,
      "df": None,
  })
  with st.chat_message("user"):
    st.markdown(user_question)

  with st.chat_message("assistant"):
    loader_placeholder = st.empty()
    loader_placeholder.markdown(
        '<div class="sahi-loader">'
        '<span class="sahi-dot"></span><span class="sahi-dot"></span><span class="sahi-dot"></span>'
        "<span>Réponse en cours…</span></div>",
        unsafe_allow_html=True,
    )
    result = ask_database(user_question, previous_messages, status_box=None)
    loader_placeholder.empty()
    st.markdown(result["answer"])

  st.session_state.messages.append({
      "role": "assistant",
      "content": result["answer"],
      "sql": result["sql"],
      "df": result["df"],
  })
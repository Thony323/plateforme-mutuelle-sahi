import os
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

# Charger le .env depuis la racine du projet si présent
PROJECT_ROOT = Path(__file__).resolve().parent.parent
env_path = PROJECT_ROOT / ".env"
if env_path.exists():
  load_dotenv(dotenv_path=env_path, override=False)
else:
  load_dotenv(override=False)


def _get_secret_fallback(key: str) -> str | None:
  try:
    import streamlit as st

    if key in st.secrets and str(st.secrets[key]).strip():
      return str(st.secrets[key]).strip()
  except Exception:
    pass
  return None


def get_engine():
  database_url = (
      os.getenv("DATABASE_URL") or _get_secret_fallback("DATABASE_URL") or ""
  ).strip()

  # En local uniquement, si aucune URL n'est définie et qu'on n'est pas sur Streamlit Cloud
  if not database_url:
    running_on_cloud = bool(os.getenv("STREAMLIT_RUNTIME_ENV")) or bool(
        _get_secret_fallback("DATABASE_URL")
    )
    if running_on_cloud:
      raise RuntimeError(
          "DATABASE_URL est manquant dans les Secrets de l'application en ligne."
      )
    database_url = "postgresql://postgres:0323@localhost:5432/mutuelle_sahi"

  if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

  parsed_url = urlparse(database_url)
  query_params = parse_qs(parsed_url.query, keep_blank_values=True)

  # Supprimer channel_binding s'il est présent (non pris en charge par psycopg2)
  query_params.pop("channel_binding", None)

  is_local = "localhost" in parsed_url.netloc or "127.0.0.1" in parsed_url.netloc

  if is_local:
    query_params.pop("sslmode", None)
    pool_kwargs = {"pool_pre_ping": True}
  else:
    if "sslmode" not in query_params:
      query_params["sslmode"] = ["require"]
    # NullPool évite les connexions fermées par Neon après inactivité
    pool_kwargs = {"poolclass": NullPool}

  new_query = urlencode(query_params, doseq=True)
  clean_url = urlunparse((
      parsed_url.scheme,
      parsed_url.netloc,
      parsed_url.path,
      parsed_url.params,
      new_query,
      parsed_url.fragment,
  ))

  return create_engine(
      clean_url,
      connect_args={"connect_timeout": 10},
      **pool_kwargs,
  )
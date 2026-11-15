import os
from sqlalchemy import create_engine
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from dotenv import load_dotenv

# Charger le fichier .env dès l'importation de la connexion
load_dotenv()

def get_engine():
    database_url = os.getenv("DATABASE_URL")
    
    if not database_url:
        # Configuration locale de secours si aucune variable n'est trouvée
        database_url = "postgresql://postgres:0323@localhost:5432/mutuelle_sahi"
    
    # Correction du protocole si nécessaire
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
        
    # Analyse de l'URL
    parsed_url = urlparse(database_url)
    query_params = parse_qs(parsed_url.query, keep_blank_values=True)
    
    # Supprimer channel_binding s'il est présent (non pris en charge par psycopg2)
    if 'channel_binding' in query_params:
        del query_params['channel_binding']
        
    # Gérer le SSL intelligemment selon l'environnement
    is_local = "localhost" in parsed_url.netloc or "127.0.0.1" in parsed_url.netloc
    
    if is_local:
        # En local, on supprime le sslmode s'il est présent ou on force sa désactivation
        if 'sslmode' in query_params:
            del query_params['sslmode']
    else:
        # Pour le Cloud (Neon, etc.), on s'assure que sslmode est à 'require'
        if 'sslmode' not in query_params:
            query_params['sslmode'] = ['require']
        
    new_query = urlencode(query_params, doseq=True)
    clean_url = urlunparse((
        parsed_url.scheme,
        parsed_url.netloc,
        parsed_url.path,
        parsed_url.params,
        new_query,
        parsed_url.fragment
    ))
    
    return create_engine(clean_url)
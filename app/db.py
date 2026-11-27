import psycopg
from psycopg.rows import dict_row


def connect(settings):
    """One connection per request keeps this simple. Use psycopg_pool when traffic grows.
    The URL must use the service role, which the browser never sees."""
    return psycopg.connect(settings.database_url, row_factory=dict_row, prepare_threshold=None)   # works with Supabase pooled connections

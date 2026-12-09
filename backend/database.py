import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
import crypto  # Ensures .env is loaded before reading DATABASE_URL

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://paas_admin:paas_secret_password@localhost:5432/paas_db",
)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """FastAPI dependency that yields a clean database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
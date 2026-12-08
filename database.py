from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
import os
from dotenv import load_dotenv

# .env फाइल को लोड करना
load_dotenv()

# .env से PostgreSQL का URL लेना
SQLALCHEMY_DATABASE_URL = os.getenv("DATABASE_URL")

# PostgreSQL कनेक्शन (Neon/Cloud SSL drop fix ke saath)
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=300
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
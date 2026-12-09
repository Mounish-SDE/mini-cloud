from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from database import Base


def _utcnow():
    return datetime.now(timezone.utc)


class App(Base):
    __tablename__ = "apps"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(64), unique=True, nullable=False, index=True)
    repo_url = Column(String(512), nullable=False)
    port = Column(Integer, nullable=True)
    current_version = Column(Integer, default=0, nullable=False)
    status = Column(String(32), default="created", nullable=False)  # running, stopped, failed
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    deployments = relationship("Deployment", back_populates="app", cascade="all, delete-orphan")
    env_vars = relationship("EnvVar", back_populates="app", cascade="all, delete-orphan")


class Deployment(Base):
    __tablename__ = "deployments"

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey("apps.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    image_tag = Column(String(128), nullable=False)
    container_id = Column(String(64), nullable=True)
    status = Column(String(32), default="active", nullable=False)  # active, superseded, rolled_back, failed
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    app = relationship("App", back_populates="deployments")


class EnvVar(Base):
    __tablename__ = "env_vars"
    __table_args__ = (UniqueConstraint("app_id", "key", name="uq_app_env_key"),)

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey("apps.id", ondelete="CASCADE"), nullable=False)
    key = Column(String(128), nullable=False)
    encrypted_value = Column(String(1024), nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    app = relationship("App", back_populates="env_vars")
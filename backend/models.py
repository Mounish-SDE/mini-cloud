from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base


class App(Base):
    __tablename__ = "apps"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    repo_url = Column(String, nullable=False)
    port = Column(Integer, nullable=True)
    custom_domain = Column(String, unique=True, nullable=True)
    current_version = Column(Integer, default=0, nullable=False)
    status = Column(String, default="pending", nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now(), server_default=func.now())

    deployments = relationship("Deployment", back_populates="app", cascade="all, delete-orphan")
    env_vars = relationship("EnvVar", back_populates="app", cascade="all, delete-orphan")


class Deployment(Base):
    __tablename__ = "deployments"

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey("apps.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    image_tag = Column(String, nullable=False)
    container_id = Column(String, nullable=True)
    status = Column(String, default="building", nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now(), server_default=func.now())

    app = relationship("App", back_populates="deployments")


class EnvVar(Base):
    __tablename__ = "env_vars"
    __table_args__ = (UniqueConstraint("app_id", "key", name="uq_app_env_key"),)

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey("apps.id", ondelete="CASCADE"), nullable=False)
    key = Column(String, nullable=False)
    encrypted_value = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=func.now(), server_default=func.now(), onupdate=func.now())

    app = relationship("App", back_populates="env_vars")


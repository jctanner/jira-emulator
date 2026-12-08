"""Jira Cloud company-managed permission schemes.

Schemes, grants and the project-to-scheme association are separate tables,
so the feature is additive for existing SQLite volumes. A project with no
association uses the default scheme. See docs/project-permissions.md.
"""

from sqlalchemy import Boolean, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from jira_emulator.database import Base


class PermissionScheme(Base):
    __tablename__ = "permission_schemes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    grants: Mapped[list["PermissionGrant"]] = relationship(
        back_populates="scheme", cascade="all, delete-orphan", order_by="PermissionGrant.id"
    )


class PermissionGrant(Base):
    __tablename__ = "permission_grants"
    __table_args__ = (UniqueConstraint("scheme_id", "permission", "holder_type", "holder_parameter"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scheme_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("permission_schemes.id", ondelete="CASCADE"), nullable=False
    )
    permission: Mapped[str] = mapped_column(String, nullable=False)
    holder_type: Mapped[str] = mapped_column(String, nullable=False)
    # For holder type "user": the accountId (the emulator's user id, as a string).
    holder_parameter: Mapped[str | None] = mapped_column(String)

    scheme: Mapped[PermissionScheme] = relationship(back_populates="grants")


class ProjectPermissionScheme(Base):
    __tablename__ = "project_permission_schemes"

    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    scheme_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("permission_schemes.id", ondelete="CASCADE"), nullable=False
    )

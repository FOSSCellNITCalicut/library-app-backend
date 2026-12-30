import enum
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, Enum, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class UserType(str, enum.Enum):
    STUDENT = "student"
    FACULTY = "faculty"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "(user_type = 'student' AND emp_id IS NULL) "
            "OR (user_type = 'faculty' AND emp_id = roll_no)",
            name="ck_users_institutional_identity",
        ),
    )

    roll_no: Mapped[str] = mapped_column(Text, primary_key=True)

    # Faculty use their employee ID as their Koha login ID. ``roll_no`` remains
    # the stable, globally unique Koha identity used by existing API routes.
    emp_id: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)

    # Internal Koha patron ID used for REST patron/circulation endpoints.
    koha_patron_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Google identity is permanently bound to one institutional account.
    google_sub: Mapped[str | None] = mapped_column(Text, unique=True, index=True, nullable=True)

    # Passing values_callable makes sure SQLAlchemy uses the ENUM's value instead of default
    # behaviour, i.e., member's name 
    user_type: Mapped[UserType] = mapped_column(
        Enum(UserType, values_callable=lambda obj: [e.value for e in obj], name="usertype"),
        default=UserType.STUDENT,
        server_default=UserType.STUDENT.value,
        nullable=False,
    )
    # Timestamp of the last interactive Google login.
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # bcrypt hash of the current refresh token -- never the raw token.
    refresh_token_hash: Mapped[str] = mapped_column(Text, nullable=False)

    # Hash of the refresh token rotated away by the last successful refresh.
    # Kept for one generation so a replay of it can be recognised as reuse;
    # NULL otherwise (fresh login, or after the session has been revoked).
    prev_refresh_token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

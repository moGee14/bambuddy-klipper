from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base

# Lifecycle: held (waits for a reviewer) -> queued -> sending -> sent | failed
KLIPPER_JOB_STATUSES = ("held", "queued", "sending", "sent", "failed")


class KlipperJob(Base):
    """A G-code file a slicer uploaded to a Klipper printer's gateway.

    Only used in the gateway modes ``review`` and ``queue``; ``forward`` hands the
    file straight to the printer and leaves no row.
    """

    __tablename__ = "klipper_jobs"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    # Path of the spooled file on Bambuddy's disk (under data/klipper_jobs/<printer_id>/)
    stored_path: Mapped[str] = mapped_column(String(500))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    # Whether the slicer asked to print right after upload (Orca "Upload and Print")
    print_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    # Plate number (1-based) for a 3MF, as the slicer sent it with the print start
    plateindex: Mapped[str | None] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="held", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

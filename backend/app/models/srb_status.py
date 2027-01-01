from datetime import datetime, timezone

from sqlalchemy import Column, String, DateTime

from app.models.invoice import Base


class SrbStatus(Base):
    """A vendor's SRB (Sindh Revenue Board) status, as a user read it on SRB's portal.

    One row per vendor tax ID, so it is there on the vendor's next invoice too. VIM
    does not query SRB itself: its ATL search has a captcha and its terms say
    "personal use", so an automatic lookup needs SRB's permission first.
    """
    __tablename__ = "srb_statuses"

    tax_id = Column(String(20), primary_key=True)     # 7-character NTN base, or the CNIC
    status = Column(String(20), nullable=False)       # active / inactive / not_registered
    checked_by = Column(String(255), nullable=True)
    checked_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

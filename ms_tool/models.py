from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, func

from database import Base


class CommitForecastSetting(Base):
    """Single-row settings for the Commit vs Forecast alert."""

    __tablename__ = "ms_cf_settings"

    id = Column(Integer, primary_key=True)
    check_weeks = Column(Integer, nullable=False, default=15)
    order_weeks = Column(Integer, nullable=False, default=21)
    start_offset = Column(Integer, nullable=False, default=0)
    urgent_weeks = Column(Integer, nullable=False, default=1)
    # Schedule: "monthly_2nd_week" = weekday of the 2nd week of the month (day 8-14), "weekly" = every week
    schedule_mode = Column(String(32), nullable=False, default="monthly_2nd_week")
    send_day = Column(Integer, nullable=False, default=4)  # Monday=0 ... Friday=4
    send_time = Column(String(5), nullable=False, default="08:00")
    is_active = Column(Boolean, nullable=False, default=False)
    send_to_ms = Column(Boolean, nullable=False, default=True)
    send_to_spl = Column(Boolean, nullable=False, default=True)
    cc_emails = Column(Text, nullable=True)
    last_sent_at = Column(DateTime, nullable=True)
    updated_by = Column(String(64), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class CommitForecastEmailLog(Base):
    __tablename__ = "ms_cf_email_log"

    id = Column(Integer, primary_key=True)
    sent_at = Column(DateTime, server_default=func.now(), index=True)
    week_label = Column(String(32))
    role = Column(String(8))  # MS | SPL | TEST
    recipient_name = Column(String(128))
    recipient_email = Column(String(256))
    row_count = Column(Integer, default=0)
    total_to_buy = Column(Integer, default=0)
    status = Column(String(16))  # sent | failed | skipped
    error = Column(Text, nullable=True)
    triggered_by = Column(String(64))

"""Stage 6: Strictly read-only SQLite query layer with parameterized templates only (CODE)."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from app.config import get_db_path


def mask_last4(value: str | None) -> str:
    """Mask phone numbers, emails, Aadhaar, or bank numbers to last 4 visible characters."""
    if not value:
        return ""
    s = str(value).strip()
    if "@" in s:
        # Mask email while preserving last 4 characters as required by API.md / SOP section 2
        if len(s) <= 4:
            return "****"
        return "*" * max(4, len(s) - 4) + s[-4:]
    digits = [ch for ch in s if ch.isalnum()]
    if len(digits) <= 4:
        return "*" * len(digits)
    last4 = "".join(digits[-4:])
    return f"******{last4}"


def mask_aadhaar(value: str | None) -> str:
    """Always mask Aadhaar to last 4 digits for every role including claims_manager (Manual 9.4)."""
    if not value:
        return ""
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if len(digits) < 4:
        return "XXXX XXXX XXXX"
    return f"XXXX XXXX {digits[-4:]}"


class ReadOnlyClaimsDB:
    """Read-only SQLite wrapper opened with mode=ro URI and parameterized templates."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = (db_path or get_db_path()).resolve()

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self._db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def get_customer(self, customer_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT customer_id, full_name, phone, email, city, preferred_language "
                "FROM customers WHERE customer_id = ? LIMIT 1",
                (customer_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_staff(self, staff_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT staff_id, full_name, role, city, email "
                "FROM staff WHERE staff_id = ? LIMIT 1",
                (staff_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_policies_for_customer(self, customer_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM policies WHERE customer_id = ? ORDER BY start_date DESC LIMIT 50",
                (customer_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_claims_for_customer(self, customer_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT c.*, p.customer_id, p.start_date, p.end_date, p.wording_version, "
                "p.make, p.model, p.engine_cc, p.registration_no, p.registration_date, "
                "p.idv, p.voluntary_deductible, p.addons, p.ncb_pct "
                "FROM claims c JOIN policies p ON c.policy_no = p.policy_no "
                "WHERE p.customer_id = ? ORDER BY c.loss_date DESC, c.claim_no DESC LIMIT 50",
                (customer_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_open_claims_for_customer(self, customer_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT c.claim_no, c.policy_no, c.status, c.loss_date, c.cause, c.loss_city, c.last_updated "
                "FROM claims c JOIN policies p ON c.policy_no = p.policy_no "
                "WHERE p.customer_id = ? AND c.status NOT IN ('settled', 'rejected') "
                "ORDER BY c.loss_date DESC LIMIT 20",
                (customer_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_policy(self, policy_no: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT p.*, cu.full_name, cu.phone, cu.email, cu.city AS customer_city "
                "FROM policies p JOIN customers cu ON p.customer_id = cu.customer_id "
                "WHERE p.policy_no = ? LIMIT 1",
                (policy_no,),
            ).fetchone()
            return dict(row) if row else None

    def get_claim_full(self, claim_no: str) -> dict[str, Any] | None:
        """Fetch claim joined with policy, customer, and garage. Callers MUST enforce permissions first."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT c.*, "
                "p.customer_id, p.start_date, p.end_date, p.wording_version, "
                "p.make, p.model, p.engine_cc, p.registration_no, p.registration_date, "
                "p.idv, p.voluntary_deductible, p.addons, p.ncb_pct, p.premium, p.channel, "
                "cu.full_name AS customer_name, cu.phone AS customer_phone, "
                "cu.email AS customer_email, cu.city AS customer_city, "
                "g.name AS garage_name, g.city AS garage_city, g.city_tier AS garage_city_tier, g.rating AS garage_rating "
                "FROM claims c "
                "JOIN policies p ON c.policy_no = p.policy_no "
                "JOIN customers cu ON p.customer_id = cu.customer_id "
                "LEFT JOIN garages g ON c.garage_id = g.garage_id "
                "WHERE c.claim_no = ? LIMIT 1",
                (claim_no,),
            ).fetchone()
            return dict(row) if row else None

    def get_claim_items(self, claim_no: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT item_id, claim_no, part_name, material, category, action, part_cost, labour_cost "
                "FROM claim_items WHERE claim_no = ? ORDER BY item_id ASC LIMIT 100",
                (claim_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_claims_for_policy_year(self, policy_no: str) -> list[dict[str, Any]]:
        """Ordered by intimation_date, claim_no for Nil Depreciation 2-claim limit (clause N3)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT claim_no, policy_no, loss_date, intimation_date, status, cause "
                "FROM claims WHERE policy_no = ? ORDER BY intimation_date ASC, claim_no ASC LIMIT 50",
                (policy_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_surveys(self, claim_no: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT survey_id, claim_no, surveyor_id, survey_type, survey_date, remarks "
                "FROM surveys WHERE claim_no = ? ORDER BY survey_date ASC LIMIT 20",
                (claim_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_payments(self, claim_no: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payment_id, claim_no, paid_on, amount, paid_to, reference "
                "FROM payments WHERE claim_no = ? ORDER BY paid_on ASC LIMIT 20",
                (claim_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_grievances(self, claim_no: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT grievance_id, customer_id, claim_no, raised_on, channel, text, status "
                "FROM grievances WHERE claim_no = ? ORDER BY raised_on ASC LIMIT 20",
                (claim_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_garage(self, garage_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT garage_id, name, city, city_tier, rating FROM garages WHERE garage_id = ? LIMIT 1",
                (garage_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_garages_by_name(self, name_fragment: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT garage_id, name, city, city_tier, rating FROM garages "
                "WHERE lower(name) LIKE ? ORDER BY garage_id ASC LIMIT 20",
                (f"%{name_fragment.lower()}%",),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_claims_by_status(self, status: str, city: str | None = None) -> int:
        with self._connect() as conn:
            if city:
                row = conn.execute(
                    "SELECT COUNT(*) FROM claims WHERE lower(status) = ? AND lower(loss_city) = ?",
                    (status.lower(), city.lower()),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM claims WHERE lower(status) = ?",
                    (status.lower(),),
                ).fetchone()
            return int(row[0]) if row else 0

    def list_distinct_cities(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT DISTINCT loss_city FROM claims ORDER BY loss_city").fetchall()
            return [str(r[0]) for r in rows if r[0]]

    def get_dashboard_stats(self) -> dict[str, Any]:
        """Return non-PII aggregated claims/policy metrics for the executive dashboard."""
        with self._connect() as conn:
            total_claims = int(conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0])
            total_policies = int(conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0])
            total_customers = int(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0])
            total_garages = int(conn.execute("SELECT COUNT(*) FROM garages").fetchone()[0])
            total_paid = int(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM payments").fetchone()[0])
            avg_estimate = int(conn.execute("SELECT COALESCE(AVG(estimate_amount), 0) FROM claims WHERE estimate_amount IS NOT NULL").fetchone()[0])
            open_grievances = int(conn.execute("SELECT COUNT(*) FROM grievances WHERE lower(status) != 'resolved'").fetchone()[0])
            total_grievances = int(conn.execute("SELECT COUNT(*) FROM grievances").fetchone()[0])

            by_status = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM claims GROUP BY status ORDER BY cnt DESC").fetchall()
            ]
            by_city = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute("SELECT loss_city, COUNT(*) AS cnt FROM claims GROUP BY loss_city ORDER BY cnt DESC LIMIT 10").fetchall()
            ]
            by_cause = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute("SELECT cause, COUNT(*) AS cnt FROM claims GROUP BY cause ORDER BY cnt DESC").fetchall()
            ]
            by_mode = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute("SELECT mode, COUNT(*) AS cnt FROM claims GROUP BY mode ORDER BY cnt DESC").fetchall()
            ]
            by_wording = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute("SELECT wording_version, COUNT(*) AS cnt FROM policies GROUP BY wording_version ORDER BY wording_version ASC").fetchall()
            ]
            # Monthly claim volume
            by_month = [
                {"label": str(r[0]), "count": int(r[1])}
                for r in conn.execute(
                    "SELECT substr(loss_date, 1, 7) AS ym, COUNT(*) AS cnt FROM claims GROUP BY ym ORDER BY ym ASC"
                ).fetchall()
            ]
            # Add-on adoption across policies
            zd = int(conn.execute("SELECT COUNT(*) FROM policies WHERE addons LIKE '%ZD%'").fetchone()[0])
            con = int(conn.execute("SELECT COUNT(*) FROM policies WHERE addons LIKE '%CON%'").fetchone()[0])
            ep = int(conn.execute("SELECT COUNT(*) FROM policies WHERE addons LIKE '%EP%'").fetchone()[0])

            return {
                "totals": {
                    "claims": total_claims,
                    "policies": total_policies,
                    "customers": total_customers,
                    "garages": total_garages,
                    "paid_inr": total_paid,
                    "avg_estimate_inr": avg_estimate,
                    "open_grievances": open_grievances,
                    "total_grievances": total_grievances,
                },
                "by_status": by_status,
                "by_city": by_city,
                "by_cause": by_cause,
                "by_mode": by_mode,
                "by_wording": by_wording,
                "by_month": by_month,
                "addons": [
                    {"label": "Nil Dep (ZD)", "count": zd},
                    {"label": "Consumables (CON)", "count": con},
                    {"label": "Engine Protect (EP)", "count": ep},
                ],
            }

    def list_all_garages(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT garage_id, name, city, city_tier, rating FROM garages ORDER BY garage_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

"""Lectura acotada para el panel. SQLite conserva la auditoría completa."""
from WM_Central.database import audit, connection


class CentralLogs:
    def append(self, message, level="INFO", *, actor="CENTRAL", origin="local",
               action="SISTEMA", result="OK"):
        return audit(actor, origin, action, result, message, level)

    def read(self, after=0, session=None):
        with connection() as conn:
            last_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM audit").fetchone()[0]
            reset = after > last_id or bool(session and session != "sqlite")
            floor = max(last_id - 500, 0)
            rows = conn.execute("SELECT * FROM audit WHERE id>? AND id<=? ORDER BY id",
                                (max(floor, 0 if reset else after), last_id)).fetchall()
        return dict(session="sqlite", last_id=last_id, reset=reset,
                    truncated=0 < after < floor,
                    entries=[dict(row) | {"message": row["details"]} for row in rows])

"""Validate the connected rules table using SELECT only."""
from app.db.supabase_client import fetch_rules
from app.engine.knowledge import Knowledge, RuleError

if __name__ == "__main__":
    try:
        kb = Knowledge(fetch_rules(active_only=False))
    except RuleError as error:
        raise SystemExit(f"Rules check failed: {error}") from None
    except Exception:
        raise SystemExit("Unable to read rules. Check .env, connectivity and SELECT permission.") from None
    print(f"Rules OK: {len(kb.rows)} validated, {sum(r['is_active'] for r in kb.rows.values())} active.")
    if len(kb.values[13]) == 3:
        print("R13 uses the original Python macro ranges because its database row only provides factor and water.")

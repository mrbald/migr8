"""Assign a region to the seeded orders, two rows per transaction."""


def migrate(ctx):
    last = int(ctx.progress.get("last_id", "0"))
    while True:
        with ctx.transaction() as tx:
            rows = tx.query(
                "SELECT id FROM orders WHERE id > %s AND region IS NULL ORDER BY id LIMIT 2",
                (last,),
            )
            if not rows:
                return
            changed = tx.executemany(
                "UPDATE orders SET region = %s WHERE id = %s AND region IS NULL",
                [("west", order_id) for (order_id,) in rows],
            )
            if changed != len(rows):
                raise RuntimeError("orders changed during the backfill")
            last = rows[-1][0]
            ctx.progress.set("last_id", str(last))

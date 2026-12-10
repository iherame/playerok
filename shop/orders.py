from .inventory import reserve
from .storage import one, schedule, stop, transaction

PROBLEMS = ('не зашёл', 'не зашел', 'не работает')
LOGIN = ('зашёл', 'зашел')


class Orders:
    def __init__(self, db, platform, clock):
        self.db = db
        self.platform = platform
        self.clock = clock

    def sync(self, deal):
        db = self.db
        if not deal:
            return None
        row = one(db, 'orders', deal.id)
        if row and (row['buyer'], row['chat'], row['product']) != (deal.buyer, deal.chat, deal.product):
            stop(db, deal.id, 'paused', 'identity')
            return None
        if deal.status != 'paid':
            if row:
                if deal.status in ('cancelled', 'refunded'):
                    if row['exposed']:
                        db.execute("UPDATE accounts SET state='review' WHERE id=?", (row['account'],))
                    else:
                        db.execute("UPDATE accounts SET state='free' WHERE id=?", (row['account'],))
                        db.execute("UPDATE orders SET account=NULL WHERE id=?", (deal.id,))
                state = {'fulfilled': 'done', 'cancelled': 'closed', 'refunded': 'closed'}.get(deal.status, 'paused')
                stop(db, deal.id, state, deal.status)
            return None
        if not one(db, 'products', deal.product):
            return None
        if not row:
            db.execute("INSERT INTO orders(id,buyer,chat,product) VALUES(?,?,?,?)",
                       (deal.id, deal.buyer, deal.chat, deal.product))
            row = one(db, 'orders', deal.id)
        if row['state'] != 'open':
            return None
        try:
            reserve(db, row, deal, self.clock())
        except ValueError:
            stop(db, deal.id, 'paused', 'binding_conflict')
            return None
        return one(db, 'orders', deal.id)

    def activity(self, row, at):
        last = max(at, row['last_msg'] or at)
        self.db.execute("UPDATE orders SET last_msg=? WHERE id=?", (last, row['id']))
        if row['code_at'] is not None:
            due = max(last, row['code_at']) + 900
            self.db.execute("UPDATE orders SET quiet=? WHERE id=?", (due, row['id']))
            schedule(self.db, row['id'], 'quiet', due)
            self.db.execute("UPDATE jobs SET due=? WHERE deal=? AND kind='quiet' AND state='ready'",
                            (due, row['id']))

    def event(self, event):
        with transaction(self.db):
            if not self.db.execute("INSERT OR IGNORE INTO events VALUES(?)", (event.id,)).rowcount:
                return
            if event.kind == 'deal':
                deal = self.platform.read(event.deal)
                if deal is None and one(self.db, 'orders', event.deal):
                    stop(self.db, event.deal, 'paused', 'missing_deal')
                else:
                    self.sync(deal)
                return
            deals = self.platform.deals_in(event.chat)
            rows = []
            for deal in deals:
                if event.at < deal.paid_at or event.author not in (deal.buyer, self.platform.seller):
                    continue
                row = self.sync(deal)
                if not row:
                    continue
                self.activity(row, event.at)
                if event.deal is not None and deal.id != event.deal:
                    continue
                if event.product is not None and deal.product != event.product:
                    continue
                if event.author == deal.buyer:
                    rows.append(row)
            self.command(event, rows)

    def command(self, event, rows):
        parts = event.text.strip().rsplit(maxsplit=1)
        cmd = event.text.strip().casefold()
        if len(parts) == 2 and parts[0].casefold() in ('код', *LOGIN):
            cmd = parts[0].casefold()
            rows = [r for r in rows if r['id'] == parts[1]]
        if cmd in PROBLEMS:
            for row in rows:
                stop(self.db, row['id'], 'paused', 'buyer_problem')
            return
        if not rows or cmd not in ('код', *LOGIN):
            return
        if len(rows) > 1:
            schedule(self.db, rows[0]['id'], 'choose', self.clock())
            return
        row = rows[0]
        if not row['account']:
            return
        if cmd == 'код':
            if (row['expires'] or 0) > self.clock():
                return
            waiting = self.db.execute("SELECT 1 FROM jobs WHERE deal=? AND kind IN ('ack','code') AND state IN ('sending','ready')",
                                      (row['id'],)).fetchone()
            if not waiting:
                schedule(self.db, row['id'], 'ack', self.clock())
        elif row['code_at'] is not None and event.at >= row['code_at']:
            if one(self.db, 'products', row['product'])['scope'] == 'login':
                self.db.execute("UPDATE orders SET basis='buyer_login' WHERE id=?", (row['id'],))
            if one(self.db, 'orders', row['id'])['basis']:
                schedule(self.db, row['id'], 'fulfill', self.clock())

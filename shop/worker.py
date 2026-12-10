import fcntl
import time
from contextlib import contextmanager

from .delivery import message
from .orders import Orders
from .playerok import WindowExpired
from .storage import attempt_id, one, schedule, stop, transaction

ACK = 'В течение 30 секунд пришлю свежий код. Он будет действовать 30 секунд с момента обновления'


class Worker(Orders):
    def __init__(self, db, platform, clock, cipher):
        super().__init__(db, platform, clock)
        self.cipher = cipher

    @contextmanager
    def ownership(self):
        path = self.db.execute('PRAGMA database_list').fetchone()[2]
        with open(path + '.worker.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def tick(self):
        with self.ownership():
            for job in self.db.execute("SELECT * FROM jobs WHERE state='sending'").fetchall():
                self.recover(job)
            for event in self.platform.events():
                self.event(event)
                self.platform.ack(event.id)
            while job := self.db.execute("SELECT * FROM jobs WHERE state='ready' AND due<=? ORDER BY due,id LIMIT 1",
                                         (self.clock(),)).fetchone():
                self.execute(job)

    def run(self):
        while True:
            try:
                self.tick()
            except (ConnectionError, TimeoutError):
                # Durable jobs/events stay available when remote reads fail.
                pass
            time.sleep(0.25)

    def finish(self, job, receipt=None):
        db = self.db
        deal, kind = job['deal'], job['kind']
        db.execute("UPDATE jobs SET state='done' WHERE id=?", (job['id'],))
        row = one(db, 'orders', deal)
        if kind == 'fulfill':
            stop(db, deal, 'done', 'seller_fulfilled')
            return
        if kind == 'credentials':
            db.execute("UPDATE orders SET credentials=1 WHERE id=?", (deal,))
        if kind == 'code':
            db.execute("UPDATE orders SET code_at=?,expires=? WHERE id=?",
                       (receipt.at, job['expires'] or (int(receipt.at) // 30 + 1) * 30, deal))
        if row['state'] == 'open':
            if kind == 'ack':
                schedule(db, deal, 'code', (int(receipt.at) // 30 + 1) * 30)
            # Activity is applied now; the event echo is deduplicated.
            self.activity(one(db, 'orders', deal), receipt.at)
        # Shared-chat activity also applies to the buyer's other open orders.
        for other in db.execute("SELECT * FROM orders WHERE chat=? AND id<>? AND state='open'",
                                (row['chat'], deal)).fetchall():
            self.activity(other, receipt.at)
        db.execute("INSERT OR IGNORE INTO events VALUES(?)", (receipt.id,))

    def recover(self, job):
        p = self.platform
        deal = p.read(job['deal'])
        with transaction(self.db):
            row = one(self.db, 'orders', job['deal'])
            same = deal and (deal.buyer, deal.chat, deal.product) == (row['buyer'], row['chat'], row['product'])
            if job['kind'] == 'fulfill' and same and deal.status == 'fulfilled':
                self.finish(job)
                return
            if job['kind'] != 'fulfill' and same:
                matches = [m for m in p.history(row['chat']) if m.attempt == job['attempt']
                           and m.author == p.seller and m.deal == row['id']
                           and m.chat == row['chat'] and m.product == row['product']]
                if len(matches) == 1:
                    self.finish(job, matches[0])
                    self.sync(deal)
                    return
            self.db.execute("UPDATE jobs SET state='unknown' WHERE id=?", (job['id'],))
            stop(self.db, row['id'], 'paused', 'unknown_' + job['kind'])
            if deal and deal.status != 'paid':
                self.sync(deal)

    def execute(self, job):
        db = self.db
        row = one(db, 'orders', job['deal'])
        # Catch missed/delayed events, including complaints, before any effect.
        for event in self.platform.history(row['chat']):
            self.event(event)
        with transaction(db):
            deal = self.platform.read(row['id'])
            row = self.sync(deal)
            current = one(db, 'jobs', job['id'])
            if current['state'] != 'ready' or current['due'] > self.clock():
                return
            if not deal:
                stop(db, job['deal'], 'paused', 'missing_deal')
            if not row:
                db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job['id'],))
                return
            kind = job['kind']
            if kind == 'refresh':
                db.execute("UPDATE jobs SET state='done' WHERE id=?", (job['id'],))
                return
            if kind == 'quiet':
                db.execute("UPDATE jobs SET state='done' WHERE id=?", (job['id'],))
                if row['basis']:
                    schedule(db, deal.id, 'fulfill', self.clock())
                else:
                    db.execute("UPDATE orders SET reason='silent',quiet=NULL WHERE id=?", (deal.id,))
                return
            if kind == 'fulfill' and not row['basis']:
                stop(db, deal.id, 'paused', 'missing_evidence')
                return
            if kind in ('ack','code') and not row['credentials']:
                stop(db, deal.id, 'paused', 'missing_credentials')
                return
            attempt = attempt_id()
            db.execute("UPDATE jobs SET state='sending',attempt=? WHERE id=?", (attempt, job['id']))
            if kind in ('credentials', 'code'):
                db.execute("UPDATE orders SET exposed=1 WHERE id=?", (deal.id,))

        # Commit the attempt BEFORE contact. Serialize local admin changes with the send.
        try:
            with transaction(db):
                deal = self.platform.read(job['deal'])
                row = self.sync(deal)
                if not row:
                    db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job['id'],))
                    return
                receipt = None
                if kind == 'fulfill':
                    self.platform.fulfill(deal, attempt)
                else:
                    end = None
                    body = ACK
                    if kind == 'choose':
                        ids = [d.id for d in self.platform.deals_in(deal.chat)
                               if d.buyer == deal.buyer and d.status == 'paid'
                               and (r := one(db, 'orders', d.id)) and r['state'] == 'open']
                        body = 'Укажите номер после команды, например «код НОМЕР». Ваши заказы: ' + ', '.join(ids)
                    if kind in ('credentials', 'code'):
                        account = one(db, 'accounts', row['account'])
                        body, end = message(self.cipher, account['payload'], kind, self.clock)
                        if body is None:
                            db.execute("UPDATE jobs SET state='ready',due=?,attempt=NULL WHERE id=?", (end, job['id']))
                            return
                        if end:
                            db.execute("UPDATE jobs SET expires=? WHERE id=?", (end, job['id']))
                    receipt = self.platform.send(deal, body, attempt, expires=end)
                self.finish(one(db, 'jobs', job['id']), receipt)
        except WindowExpired:
            with transaction(db):
                db.execute("UPDATE jobs SET state='ready',due=?,attempt=NULL WHERE id=?",
                           (self.clock(), job['id']))
        except (TimeoutError, ConnectionError):
            # Leave the committed attempt for reconciliation before the next dispatch.
            self.recover(one(db, 'jobs', job['id']))

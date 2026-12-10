import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet

from . import inventory
from .delivery import create_key, private_read
from .playerok import live
from .storage import connect, one, schedule, transaction


def edit(db, action, deal, now, account=None, outcome=None):
    row = one(db, 'orders', deal)
    if not row:
        raise ValueError("Сделка не найдена")
    product = one(db, 'products', row['product'])
    if action == 'resume':
        if row['state'] != 'paused':
            raise ValueError("Только для приостановленной сделки")
        uncertain = db.execute("SELECT * FROM jobs WHERE deal=? AND state='unknown'", (deal,)).fetchall()
        if uncertain and not outcome:
            raise ValueError("Сверьте историю или статус, затем укажите --outcome sent или absent")
        for job in uncertain:
            if outcome == 'sent' and job['kind'] == 'fulfill':
                db.execute("UPDATE orders SET state='done',reason='seller_verified' WHERE id=?", (deal,))
                db.execute("UPDATE jobs SET state='done' WHERE id=?", (job['id'],))
                return
            if outcome == 'sent' and job['kind'] == 'credentials':
                db.execute("UPDATE orders SET credentials=1 WHERE id=?", (deal,))
            db.execute("UPDATE jobs SET state=? WHERE id=?",
                       ('manual_sent' if outcome == 'sent' else 'manual_absent', job['id']))
        db.execute("UPDATE orders SET state='open',reason=NULL,basis=NULL WHERE id=?", (deal,))
        row = one(db, 'orders', deal)
        if row['account'] and not row['credentials'] and product['mode'] == 'bot':
            schedule(db, deal, 'credentials', now)
        if row['code_at'] is not None:
            due = max(row['last_msg'], row['code_at']) + 900
            db.execute("UPDATE orders SET quiet=? WHERE id=?", (due, deal))
            schedule(db, deal, 'quiet', due)
        schedule(db, deal, 'refresh', now)
    elif row['state'] != 'open':
        raise ValueError("Требуется открытая сделка")
    elif action == 'bind':
        if product['mode'] != 'builtin':
            raise ValueError("Ручная привязка предназначена для встроенной выдачи")
        inventory.reserve(db, row, SimpleNamespace(id=deal, binding=None), now, account)
    elif action == 'confirm':
        if not row['credentials']:
            raise ValueError("Передача данных ещё не подтверждена")
        db.execute("UPDATE orders SET basis='seller_verified',reason=NULL WHERE id=?", (deal,))
        if row['quiet'] is None or row['quiet'] <= now:
            schedule(db, deal, 'fulfill', now)


def main():
    parser = argparse.ArgumentParser(description='Локальный склад Playerok')
    parser.add_argument('--db', default='state/shop.sqlite')
    parser.add_argument('--key', default=str(Path.home()/'.config/playerok-shop/store.key'))
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ('init', 'stock', 'problems', 'demo', 'live'):
        sub.add_parser(name)
    p = sub.add_parser('product')
    p.add_argument('id')
    p.add_argument('mode', choices=['builtin','bot'])
    p.add_argument('scope', choices=['login','seller'])
    p.add_argument('promise')
    sub.add_parser('import').add_argument('file')
    for name in ('bind','confirm','resume','status'):
        p = sub.add_parser(name)
        p.add_argument('deal')
        if name == 'bind':
            p.add_argument('account')
        if name == 'resume':
            p.add_argument('--outcome', choices=['sent','absent'])
    args = parser.parse_args()
    if args.action == 'live':
        live()
    if args.action == 'demo':
        from .demo import demo
        demo()
        return
    os.umask(0o077)
    if args.action == 'init':
        if not Path(args.key).exists():
            if Path(args.db).exists():
                raise ValueError("База существует. Восстановите её исходный ключ")
            create_key(args.key)
        Fernet(private_read(args.key))
    elif not Path(args.db).is_file():
        raise ValueError("Сначала выполните init")
    db = connect(args.db)
    try:
        with transaction(db):
            if args.action == 'product':
                if not args.promise.strip():
                    raise ValueError("Укажите состав передачи")
                db.execute("INSERT INTO products VALUES(?,?,?,?)", (args.id,args.mode,args.scope,args.promise))
            elif args.action == 'import':
                items = json.loads(private_read(args.file))
                if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                    raise ValueError("Ожидается массив записей")
                cipher = Fernet(private_read(args.key))
                for item in items:
                    inventory.add(db, cipher, item)
                for row in db.execute("SELECT id FROM orders WHERE reason='stock' AND state='open'"):
                    schedule(db, row['id'], 'refresh', time.time())
                print(f"Импортировано записей — {len(items)}")
            elif args.action in ('bind','resume','confirm'):
                edit(db,args.action,args.deal,time.time(),getattr(args,'account',None),getattr(args,'outcome',None))
            elif args.action == 'stock':
                for row in db.execute("""SELECT p.id,COUNT(a.id),COUNT(CASE WHEN a.state='free' THEN 1 END),
                         COUNT(CASE WHEN a.state='review' THEN 1 END) FROM products p
                         LEFT JOIN accounts a ON p.id=a.product GROUP BY p.id"""):
                    print(f"{row[0]} всего={row[1]} свободно={row[2]} проверка={row[3]}")
            elif args.action in ('status','problems'):
                sql = "SELECT id,product,account,state,reason,basis,quiet FROM orders WHERE "
                if args.action == 'status':
                    rows = db.execute(sql + "id=?", (args.deal,))
                else:
                    rows = db.execute(sql + "state='paused' OR (state='open' AND reason IS NOT NULL) OR EXISTS (SELECT 1 FROM accounts a WHERE a.id=orders.account AND a.state='review')")
                for row in rows:
                    print(json.dumps(dict(row), ensure_ascii=False))
    finally:
        db.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        # Never echo import contents or database parameter values.
        if isinstance(exc, ValueError) and type(exc) is ValueError:
            raise SystemExit(str(exc)) from None
        raise SystemExit(f"Операция отклонена ({type(exc).__name__})") from None

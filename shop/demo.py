import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.fernet import Fernet

from .delivery import create_key, private_read
from .inventory import add
from .playerok import Deal, Fake
from .storage import connect, one, transaction
from .worker import Worker


class Clock:
    def __init__(self, value=43200):
        self.value = value

    def __call__(self):
        return self.value


def sample(account='fixture-1'):
    return dict(account=account, product='game-demo', login=f'{account}@example.invalid',
                password='fictional-demo-password', format='TOTP', algorithm='SHA1',
                period=30, digits=6, secret='GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ')


def demo():
    with TemporaryDirectory() as root:
        path = Path(root)
        create_key(path/'demo.key')
        cipher = Fernet(private_read(path/'demo.key'))
        db = connect(path/'demo.sqlite')
        try:
            file = path/'import.json'
            file.touch(mode=0o600)
            file.write_text(json.dumps([sample()]))
            with transaction(db):
                db.execute("INSERT INTO products VALUES('game-demo','bot','login','Доступ до первого входа')")
                for item in json.loads(private_read(file)):
                    add(db, cipher, item)
            clock = Clock()
            remote = Fake(clock)
            worker = Worker(db, remote, clock, cipher)
            deal = Deal('DEMO-1','demo-buyer','demo-chat','game-demo')
            remote.put(deal)
            worker.tick()
            print('DEMO-1 — оплата проверена, аккаунт закреплён, данные отправлены')
            remote.chat(deal.chat, deal.buyer, 'код')
            worker.tick()
            clock.value += 31
            worker.tick()
            if one(db, 'orders', deal.id)['code_at'] != clock():
                raise RuntimeError('Сбой выдачи кода')
            print('DEMO-1 — свежий код отправлен, осталось 29 секунд')
            remote.chat(deal.chat, deal.buyer, '  ЗАШЕЛ  ')
            worker.tick()
            if remote.marks != [deal.id] or one(db,'orders',deal.id)['state'] != 'done':
                raise RuntimeError('Сбой завершения демосценария')
            print('DEMO-1 — вход подтверждён, продавец поставил «Я выполнил» один раз')
        finally:
            db.close()

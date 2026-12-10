import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from cryptography.fernet import Fernet

from shop.admin import edit
from shop.delivery import generator, private_read
from shop.demo import Clock, sample
from shop.inventory import add
from shop.playerok import Deal, Event, Fake
from shop.storage import connect, one, transaction
from shop.worker import Worker


class ShopTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'db'
        self.db = connect(self.path)
        self.addCleanup(lambda: self.db.close())
        self.clock = Clock(43199)
        self.p = Fake(self.clock)
        self.key = Fernet(Fernet.generate_key())
        self.worker = Worker(self.db, self.p, self.clock, self.key)
        self.d = Deal('101','buyer','chat','game-demo')
        self.db.execute("INSERT INTO products VALUES('game-demo','bot','login','Первый вход')")
        for aid in ('A','B'):
            add(self.db, self.key, sample(aid))

    def msg(self, text, author='buyer', chat='chat', **kw):
        return self.p.chat(chat, author, text, **kw)

    def pay(self):
        self.p.put(self.d)
        self.worker.tick()

    def code(self):
        self.pay()
        self.msg('код')
        self.worker.tick()
        self.clock.value = 43200
        self.worker.tick()

    def row(self):
        return one(self.db,'orders','101')

    def outgoing(self, prefix=''):
        return [m for m in self.p.messages if m.author == self.p.seller and m.text.startswith(prefix)]

    def restart(self):
        self.db.close()
        self.db = connect(self.path)
        self.worker = Worker(self.db,self.p,self.clock,self.key)

    def test_concurrent_purchases_and_replay(self):
        deals = [self.d, replace(self.d,id='102')]
        barrier = threading.Barrier(2)
        def buy(deal):
            db = connect(self.path)
            try:
                barrier.wait()
                w = Worker(db,self.p,self.clock,self.key)
                with transaction(db):
                    return w.sync(deal)['account']
            finally:
                db.close()
        with ThreadPoolExecutor(2) as pool:
            accounts = list(pool.map(buy,deals))
        self.assertEqual(set(accounts), {'A','B'})
        with transaction(self.db):
            self.assertEqual(self.worker.sync(self.d)['account'], accounts[0])

    def test_blocked_statuses(self):
        for status in ('unpaid','cancelled','refunded','fulfilled','disputed','unknown'):
            self.p.put(replace(self.d,status=status))
            self.msg('я оплатил')
            self.msg('код')
            self.worker.tick()
        self.assertFalse(self.outgoing())
        self.assertIsNone(self.row())

    def test_foreign_context(self):
        self.pay()
        self.msg('код',author='other')
        self.msg('код',chat='wrong')
        self.msg('код',deal='wrong')
        self.msg('код',product='wrong')
        self.worker.tick()
        self.assertEqual(len(self.outgoing()),1)

    def test_select_and_early_command(self):
        self.p.deals = {d.id:d for d in (self.d,replace(self.d,id='102'),replace(self.d,id='103',buyer='other',chat='other'))}
        self.msg('код')
        self.worker.tick()
        prompt = self.outgoing('Укажите')[0].text
        self.assertIn('101',prompt)
        self.assertIn('102',prompt)
        self.assertNotIn('103',prompt)
        self.msg('код 102')
        self.worker.tick()
        self.clock.value += 1
        self.worker.tick()
        self.assertEqual([m.deal for m in self.outgoing('Код:')],['102'])

    def test_coalesce_late_and_repeat(self):
        self.pay()
        self.msg('код')
        self.msg(' код ')
        self.worker.tick()
        self.assertEqual(len(self.outgoing('В течение')),1)
        self.clock.value = 43261
        self.worker.tick()
        expected = generator(sample()).generate(43261).decode()
        self.assertIn(f'{expected}. Осталось 29 секунд',self.outgoing('Код:')[0].text)
        self.msg('код')
        self.worker.tick()
        self.assertEqual(len(self.outgoing('В течение')),1)
        self.clock.value = 43290
        self.msg('код')
        self.worker.tick()
        self.clock.value += 30
        self.worker.tick()
        self.assertIn('Осталось 30 секунд',self.outgoing('Код:')[1].text)

    def test_vectors_and_validation(self):
        for timestamp, code in [(59,'287082'),(1111111109,'081804'),(1234567890,'005924'),(2000000000,'279037')]:
            self.assertEqual(generator(sample()).generate(timestamp).decode(),code)
        for override in [dict(format='unknown'),dict(secret='!'*32),dict(period=60),dict(algorithm='MD5'),dict(digits=8)]:
            with self.assertRaises(ValueError):
                add(self.db,self.key,sample('bad') | override)
        self.assertIsNone(one(self.db,'accounts','bad'))

    def test_timer_history_and_restart(self):
        self.code()
        self.assertEqual(self.row()['quiet'],44100)
        self.clock.value = 43200+14*60
        event = self.msg('Проверяю',author=self.p.seller)
        self.worker.tick()
        self.assertEqual(self.row()['quiet'],43200+29*60)
        self.clock.value = 43200+20*60
        self.restart()
        self.p.pending[event.id] = event
        self.worker.tick()
        self.assertEqual(self.row()['quiet'],43200+29*60)
        self.clock.value += 9*60
        self.worker.tick()
        self.assertEqual(self.row()['reason'],'silent')
        self.assertEqual(self.p.read('101').status,'paid')

    def test_missed_history_at_timeout(self):
        self.code()
        self.clock.value += 899
        self.msg('Помогите')
        self.p.pending.clear()
        self.clock.value += 61
        self.worker.tick()
        self.assertEqual(self.row()['quiet'],43200+899+900)
        self.assertFalse(self.p.marks)

    def test_login_at_timer(self):
        self.code()
        self.clock.value += 900
        self.msg('   ЗАШЕЛ ')
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.p.marks,['101'])
        self.assertEqual(self.row()['basis'],'buyer_login')

    def test_pause_resume(self):
        self.code()
        self.msg('не зашёл')
        self.msg('зашёл')
        self.worker.tick()
        self.clock.value += 1000
        self.worker.tick()
        self.assertEqual(self.row()['state'],'paused')
        self.assertFalse(self.p.marks)
        with transaction(self.db):
            edit(self.db,'resume','101',self.clock())
        self.msg('зашёл')
        self.worker.tick()
        self.assertEqual(self.p.marks,['101'])

    def test_permanent_control(self):
        self.db.execute("UPDATE products SET scope='seller',promise='Постоянный контроль над 2FA'")
        self.code()
        self.msg('зашёл')
        self.worker.tick()
        self.assertIsNone(self.row()['basis'])
        with transaction(self.db):
            edit(self.db,'confirm','101',self.clock())
        self.clock.value += 900
        self.worker.tick()
        self.assertEqual(self.p.marks,['101'])
        self.assertEqual(self.row()['basis'],'seller_verified')

    def test_refund_while_waiting(self):
        self.pay()
        self.msg('код')
        self.worker.tick()
        self.p.deals['101'] = replace(self.d,status='refunded')
        self.clock.value += 1
        self.worker.tick()
        self.assertFalse(self.outgoing('Код:'))
        self.assertEqual(one(self.db,'accounts','A')['state'],'review')

    def test_dispute_before_mark(self):
        self.code()
        self.worker.event(self.msg('зашёл'))
        self.p.deals['101'] = replace(self.d,status='disputed')
        self.worker.tick()
        self.assertFalse(self.p.marks)
        self.assertEqual(self.row()['state'],'paused')

    def test_builtin_manual(self):
        self.db.execute("UPDATE products SET mode='builtin'")
        self.pay()
        self.assertIsNone(self.row()['account'])
        self.msg('код')
        self.worker.tick()
        self.assertFalse(self.outgoing())
        with transaction(self.db):
            edit(self.db,'bind','101',self.clock(),account='B')
        self.msg('код')
        self.worker.tick()
        self.clock.value += 1
        self.worker.tick()
        self.assertEqual(self.row()['account'],'B')
        self.assertEqual(len(self.outgoing('Код:')),1)
        self.assertFalse(self.outgoing('Логин'))

    def test_builtin_platform_binding(self):
        self.db.execute("UPDATE products SET mode='builtin'")
        self.d = replace(self.d,binding='B')
        self.pay()
        self.assertEqual(self.row()['account'],'B')
        self.assertFalse(self.outgoing())

    def test_empty_stock(self):
        self.db.execute("DELETE FROM accounts")
        self.pay()
        self.assertEqual(self.row()['reason'],'stock')
        self.assertFalse(self.outgoing())

    def test_lost_send_reply(self):
        self.pay()
        self.msg('код')
        self.worker.tick()
        self.p.lose.add('send')
        self.clock.value += 1
        self.worker.tick()
        self.restart()
        self.worker.tick()
        self.assertEqual(len(self.outgoing('Код:')),1)
        self.assertEqual(self.row()['expires'],43230)
        self.assertEqual(self.row()['quiet'],44100)

    def test_indeterminate_reply(self):
        self.p.hide_attempts = True
        self.p.lose.add('send')
        self.pay()
        self.restart()
        self.worker.tick()
        self.assertEqual(len(self.outgoing()),1)
        self.assertEqual(self.row()['reason'],'unknown_credentials')

    def test_lost_fulfillment_reply(self):
        self.code()
        self.p.lose.add('fulfill')
        self.msg('зашёл')
        self.worker.tick()
        self.restart()
        self.worker.tick()
        self.assertEqual(self.p.marks,['101'])
        self.assertEqual(self.row()['state'],'done')

    def test_import_permissions_and_redaction(self):
        file = Path(self.temp.name)/'import'
        file.touch()
        os.chmod(file,0o644)
        with self.assertRaises(ValueError):
            private_read(file)
        self.code()
        dump = '\n'.join(self.db.iterdump())
        self.assertNotIn(sample()['secret'],dump)
        self.assertNotIn(sample()['password'],dump)
        self.assertNotIn(self.outgoing('Код:')[0].text,dump)

    def test_expiry_at_transport_boundary(self):
        self.pay()
        self.msg('код')
        self.worker.tick()
        self.clock.value += 1
        send = self.p.send
        def delayed(*args, **kwargs):
            self.p.send = send
            self.clock.value += 31
            return send(*args, **kwargs)
        self.p.send = delayed
        self.worker.tick()
        self.assertEqual(len(self.outgoing('Код:')),1)
        self.assertIn(generator(sample()).generate(self.clock()).decode(),self.outgoing('Код:')[0].text)
        self.assertIn('29 секунд',self.outgoing('Код:')[0].text)

    def test_crash_after_remote_write(self):
        for kind in ('credentials','fulfill'):
            with self.subTest(kind=kind):
                fn = self.p.failure
                def crash(_):
                    raise SystemExit
                self.p.failure = crash
                if kind == 'credentials':
                    self.p.put(self.d)
                else:
                    self.msg('зашёл')
                with self.assertRaises(SystemExit):
                    self.worker.tick()
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs WHERE state='sending'").fetchone()[0],1)
                self.p.failure = fn
                self.restart()
                self.worker.tick()
                if kind == 'credentials':
                    self.assertTrue(self.row()['credentials'])
                    self.assertEqual(len(self.outgoing('Логин')),1)
                    self.code()
                else:
                    self.assertEqual(self.row()['state'],'done')
                    self.assertEqual(self.p.marks,['101'])

    def test_old_chat_cannot_select_new_sale(self):
        self.p.deals[self.d.id] = replace(self.d,paid_at=self.clock())
        self.p.emit(Event('old',self.clock()-60,None,'chat','buyer','код'))
        self.worker.tick()
        self.assertFalse(self.outgoing())

    def test_old_confirmation_before_issue_ignored(self):
        self.code()
        self.p.emit(Event('late',43100,'101','chat','buyer','зашёл'))
        self.worker.tick()
        self.assertFalse(self.p.marks)

    def test_duplicate_account_under_another_id(self):
        item = sample('A') | {'account':'C'}
        with self.assertRaises(ValueError):
            with transaction(self.db):
                add(self.db,self.key,item)
        self.assertIsNone(one(self.db,'accounts','C'))

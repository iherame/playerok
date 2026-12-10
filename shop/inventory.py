import json

from cryptography.fernet import InvalidToken

from .delivery import seal
from .storage import one, schedule


def add(db, cipher, item):
    if not all(isinstance(item.get(k), str) and item[k].strip() for k in ('account', 'product')):
        raise ValueError("Нужны идентификаторы аккаунта и товара")
    payload = seal(cipher, item)
    # The small local stock allows duplicate checks without a plaintext login index.
    for row in db.execute("SELECT product,payload FROM accounts"):
        try:
            stored = json.loads(cipher.decrypt(row['payload']))
        except InvalidToken:
            raise ValueError("Ключ не соответствует существующему складу") from None
        if row['product'] == item['product'] and stored['login'] == item['login']:
            raise ValueError("Этот логин уже есть на складе товара")
    db.execute("INSERT INTO accounts(id,product,payload) VALUES(?,?,?)",
               (item['account'], item['product'], payload))


def reserve(db, order, deal, now, manual=None):
    """Caller owns BEGIN IMMEDIATE; platform binding IDs are verified by the adapter."""
    mode = one(db, 'products', order['product'])['mode']
    if order['account']:
        if mode == 'builtin' and (manual or deal.binding) not in (None, order['account']):
            raise ValueError("Конфликт привязки")
        return
    if mode == 'builtin':
        if manual and deal.binding and manual != deal.binding:
            raise ValueError("Конфликт привязки")
        wanted = manual or deal.binding
        row = one(db, 'accounts', wanted)
        reason = 'binding'
    else:
        row = db.execute("SELECT id,product,state FROM accounts WHERE product=? AND state='free' ORDER BY id LIMIT 1",
                         (order['product'],)).fetchone()
        reason = 'stock'
    if not row or row['product'] != order['product'] or row['state'] != 'free':
        if manual:
            raise ValueError("Аккаунт недоступен для этой сделки")
        db.execute("UPDATE orders SET reason=? WHERE id=?", (reason, deal.id))
        return
    db.execute("UPDATE accounts SET state='reserved' WHERE id=?", (row['id'],))
    builtin = int(mode == 'builtin')
    db.execute("UPDATE orders SET account=?,reason=NULL,exposed=?,credentials=? WHERE id=?",
               (row['id'], builtin, builtin, deal.id))
    if not builtin:
        schedule(db, deal.id, 'credentials', now)

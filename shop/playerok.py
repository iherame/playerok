"""Internal contract v1. All statuses here belong to the simulator."""
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import uuid4


@dataclass(frozen=True)
class Deal:
    id: str
    buyer: str
    chat: str
    product: str
    status: str = 'paid'
    binding: str | None = None
    paid_at: float = 0


@dataclass(frozen=True)
class Event:
    id: str
    at: float
    deal: str | None
    chat: str = ''
    author: str = ''
    text: str = ''
    product: str | None = None
    attempt: str | None = None
    kind: str = 'message'


class WindowExpired(Exception):
    """Adapter proved that nothing was sent before the deadline."""


class Platform(Protocol):
    seller: str
    def read(self, deal: str) -> Deal | None: ...
    def deals_in(self, chat: str) -> list[Deal]: ...
    def history(self, chat: str) -> list[Event]: ...
    def events(self) -> list[Event]: ...
    def ack(self, event: str) -> None: ...
    def send(self, deal: Deal, text: str, attempt: str, expires: float | None = None) -> Event: ...
    def fulfill(self, deal: Deal, attempt: str) -> None: ...


class Fake:
    seller = 'demo-seller'

    def __init__(self, clock):
        self.clock = clock
        self.deals = {}
        self.messages = []
        self.pending = {}
        self.marks = []
        self.lose = set()
        self.hide_attempts = False

    def put(self, deal):
        self.deals[deal.id] = deal
        self.emit(Event(uuid4().hex, self.clock(), deal.id, kind='deal'))

    def emit(self, event):
        self.pending[event.id] = event
        if event.kind == 'message':
            self.messages.append(event)
        return event

    def chat(self, chat, author, text, deal=None, product=None):
        return self.emit(Event(uuid4().hex, self.clock(), deal, chat, author, text, product))

    def read(self, deal):
        return self.deals.get(deal)

    def deals_in(self, chat):
        return [d for d in self.deals.values() if d.chat == chat]

    def events(self):
        return list(self.pending.values())

    def ack(self, event):
        self.pending.pop(event, None)

    def history(self, chat):
        return [replace(m, attempt=None) if self.hide_attempts else m
                for m in self.messages if m.chat == chat]

    def failure(self, kind):
        if kind in self.lose:
            self.lose.remove(kind)
            raise TimeoutError

    def send(self, deal, text, attempt, expires=None):
        at = self.clock()
        if expires is not None and at >= expires:
            raise WindowExpired
        event = self.emit(Event(uuid4().hex, at, deal.id, deal.chat,
                                self.seller, text, deal.product, attempt))
        self.failure('send')
        return event

    def fulfill(self, deal, attempt):
        if self.read(deal.id).status != 'paid':
            raise ValueError("Сделка закрыта")
        self.deals[deal.id] = replace(deal, status='fulfilled')
        self.marks.append(deal.id)
        self.failure('fulfill')


def live():
    raise ValueError("Рабочий режим отключён: интерфейс Playerok не подтверждён")

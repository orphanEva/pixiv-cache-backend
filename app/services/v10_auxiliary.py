"""Bounded in-process archive-only account pool; no account graph or credentials in Redis."""
from dataclasses import dataclass
import time

from app.queues.v10_archive_dispatch import positive_id


@dataclass
class AuxiliarySlot:
    account_id: str
    archive: object
    busy: bool = False
    retry_after: float = 0


class AuxiliaryArchivePool:
    def __init__(self, accounts=()):
        self.slots=[]
        for account_id,archive in accounts:
            aid=positive_id(account_id)
            if (archive.primary or not getattr(archive.client,'public_only',False)
                    or any(s.account_id==aid for s in self.slots)):
                raise ValueError('Invalid auxiliary archive service')
            self.slots.append(AuxiliarySlot(aid,archive))
        self.position=0

    def acquire(self):
        """Nonblocking round-robin. Each slot owns an independent SDK/client."""
        for i in range(len(self.slots)):
            index=(self.position+i)%len(self.slots)
            slot=self.slots[index]
            if not slot.busy and slot.retry_after<=time.monotonic():
                slot.busy=True
                self.position=(index+1)%len(self.slots)
                return slot
        return None

    def release(self,slot,*,auth_failed=False):
        if auth_failed:slot.retry_after=time.monotonic()+300
        slot.busy=False

    def status(self):
        return {'configured':len(self.slots),'busy':sum(s.busy for s in self.slots),
                'auth_cooldown':sum(s.retry_after>time.monotonic() for s in self.slots)}

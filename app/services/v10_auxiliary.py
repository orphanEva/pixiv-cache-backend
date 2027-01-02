"""Bounded in-process public-read and archive account pool; no account graph or credentials in Redis."""
from dataclasses import dataclass
import time

from app.queues.v10_archive_dispatch import positive_id
from app.core.errors import PixivAuthError, PixivAuthenticationUnavailableError, PixivAuthenticationError, PixivRemoteError
from app.services.v10_monitor import update


class AuxiliaryReadDeferred(PixivRemoteError):
    """A helper auth failure is not a primary auth failure."""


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

    def acquire(self, account_id=None):
        """Nonblocking round-robin. Each slot owns an independent SDK/client."""
        for i in range(len(self.slots)):
            index=(self.position+i)%len(self.slots)
            slot=self.slots[index]
            if (account_id is None or slot.account_id==account_id) and not slot.busy and slot.retry_after<=time.monotonic():
                slot.busy=True
                self.position=(index+1)%len(self.slots)
                return slot
        return None


    async def read(self, slot, method, *args):
        """Only public author reads. Always release the shared account slot."""
        auth_failed=False
        try:
            if method not in ('get_author_profile','discover_author_illusts','discover_author_novels'):
                raise ValueError('Not a public author read')
            client=slot.archive.client
            update(account_id=slot.account_id)
            if positive_id(await client.get_authenticated_user_id())!=slot.account_id:
                raise PixivAuthenticationError('Auxiliary account identity mismatch')
            result=await getattr(client,method)(*args)
            if positive_id(await client.get_authenticated_user_id())!=slot.account_id:
                raise PixivAuthenticationError('Auxiliary account identity mismatch')
            return result
        except (PixivAuthError,PixivAuthenticationUnavailableError) as exc:
            auth_failed=True
            raise AuxiliaryReadDeferred('Auxiliary authentication unavailable') from exc
        finally:
            self.release(slot,auth_failed=auth_failed)

    def release(self,slot,*,auth_failed=False):
        if auth_failed:slot.retry_after=time.monotonic()+300
        slot.busy=False

    def status(self):
        return {'configured':len(self.slots),'busy':sum(s.busy for s in self.slots),
                'auth_cooldown':sum(s.retry_after>time.monotonic() for s in self.slots)}

"""Biblio: no listing API. The shop's stock goes as a file uploaded to Biblio's FTP server
(``BOOKSTORE_BIBLIO_HOST``, ftp.biblio.com), in the tab-delimited layout or UIEE (``BOOKSTORE_BIBLIO_FORMAT``).

Biblio merges an upload by SKU: a row adds or updates a listing, and a row with quantity 0 removes one. So
each file carries every copy that may be listed (quantity 1) and every Biblio listing that must end
(quantity 0); a file whose name contains ``purge`` replaces the whole inventory instead (``bookstore
channels sync biblio --purge``, which Biblio suggests every few months).

The connection is FTP over TLS (``ftps``, the default: the password never crosses in clear) or plain FTP
(``ftp``). SFTP needs the paramiko package, which this shop does not install, so ``sftp`` is refused with a
clear error. Orders from Biblio come by email; a person enters them (``POST /api/v1/channels/biblio/orders``
or ``bookstore channels import-order biblio``).
"""

from __future__ import annotations

import ftplib
import io
import socket
import ssl

from django.utils import timezone

from .. import SLUG
from ..conf import current
from .base import Adapter, Result
from .http import ProviderError, TransientError

PROVIDER = "biblio"
FTP_CLASSES: dict[str, type[ftplib.FTP]] = {"ftps": ftplib.FTP_TLS, "ftp": ftplib.FTP}   # tests put a fake here


def file_name(*, purge: bool = False) -> str:
    """``1984-bookstore-20261215-143000.txt``: Biblio reads ``.txt`` files and purges on a name with "purge"."""
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    return f"{SLUG}-{'purge-' if purge else ''}{stamp}.txt"


def upload(content: bytes, name: str) -> None:
    """Send one file to Biblio's FTP server. Errors name the server's answer, never the password."""
    s = current()
    if s.biblio_protocol == "sftp":
        raise ProviderError(PROVIDER, "SFTP needs the paramiko package, which is not installed; set BOOKSTORE_BIBLIO_PROTOCOL=ftps")
    factory = FTP_CLASSES[s.biblio_protocol]
    try:
        ftp = factory(timeout=s.http_timeout * 4)
        try:
            ftp.connect(s.biblio_host, 21)
            ftp.login(s.biblio_user or "", s.biblio_password or "")   # FTP_TLS secures the connection before this
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()                                          # and the file's own connection too
            ftp.set_pasv(True)
            ftp.storbinary(f"STOR {name}", io.BytesIO(content))
        finally:
            try:
                ftp.quit()
            except (OSError, ftplib.Error):
                ftp.close()
    except ftplib.error_perm as exc:
        raise ProviderError(PROVIDER, f"the server refused: {str(exc)[:200]}") from exc
    except (ftplib.error_temp, ftplib.error_reply, socket.timeout, ssl.SSLError, OSError, EOFError) as exc:
        raise TransientError(PROVIDER, f"the upload failed: {type(exc).__name__}: {str(exc)[:200]}") from exc


class Biblio(Adapter):
    name = PROVIDER
    label = "Biblio"
    batch = True

    def upsert(self, item, listing) -> Result:   # pragma: no cover - batch: services.upload_biblio sends the file
        raise NotImplementedError("Biblio's listings change by uploading a file")

    def end(self, listing) -> Result:   # pragma: no cover
        raise NotImplementedError("Biblio's listings change by uploading a file")

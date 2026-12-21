"""Real XMPP counterpart client for the lab route campaign.

slixmpp is a campaign-only dependency (the lab's own environment does
not carry it), so nothing offline imports this module: qualify.py loads
it inside the campaign function. The client is a real wire peer, not a
fixture server — the IRC campaign's pydle counterpart pattern, on the
adapter's own SDK family.
"""

import asyncio
import ssl

CLIENT = "jabber:client"
OOB_NAMESPACE = "jabber:x:oob"
SID_NAMESPACE = "urn:xmpp:sid:0"


class Counterpart:
    """One disposable account that exchanges text and attachments.

    Received stanzas are recorded as plain dicts (bare sender, message
    type, body, out-of-band URL, room-issued stanza ids) so the campaign
    asserts wire facts without re-parsing XML. Echoes of the counterpart's
    own MUC messages are ignored by nickname, like any real participant.
    """

    def __init__(self, *, jid, password, host, port, nickname):
        from slixmpp import ClientXMPP

        self.jid = jid
        self.nickname = nickname
        self.client = ClientXMPP(jid, password)
        # The same posture as the adapter's own binding: default context,
        # so SSL_CERT_FILE is what makes the campaign CA trusted, with
        # hostname checks against the XMPP domain retained.
        self.client.ssl_context = ssl.create_default_context()
        self.client.enable_plaintext = False
        self.client.enable_starttls = True
        self.client.enable_direct_tls = True
        for plugin in ("xep_0030", "xep_0045", "xep_0199", "xep_0363"):
            self.client.register_plugin(plugin)
        self.host = host
        self.port = port
        self.received: list[dict] = []
        self._wake: dict[str, asyncio.Event] = {}
        self.client.add_event_handler("session_start", self._session_started)
        self.client.add_event_handler("message", self._message)

    async def _session_started(self, _event):
        self.client.send_presence()

    async def start(self):
        # The connection attempt runs on its own future (the adapter's
        # pattern); readiness is the session_start event, which fires
        # after SASL and resource binding, before any room or upload work.
        self.client.connect(self.host, self.port)
        await self.client.wait_until("session_start", timeout=30)

    async def stop(self):
        self.client.disconnect()

    def _record(self, entry):
        self.received.append(entry)
        for event in self._wake.values():
            event.set()

    async def _message(self, message):
        stanza = message.xml
        if stanza.tag != f"{{{CLIENT}}}message":
            return
        sender = stanza.get("from", "")
        bare, _, nickname = sender.partition("/")
        kind = stanza.get("type", "normal")
        if kind == "groupchat" and nickname == self.nickname:
            return
        bodies = [
            child.text or "" for child in stanza if child.tag == f"{{{CLIENT}}}body"
        ]
        url = None
        references = stanza.findall(f"{{{OOB_NAMESPACE}}}x")
        if len(references) == 1:
            urls = references[0].findall(f"{{{OOB_NAMESPACE}}}url")
            if len(urls) == 1:
                url = (urls[0].text or "").strip() or None
        stanza_ids = [
            entry.get("id", "")
            for entry in stanza.findall(f"{{{SID_NAMESPACE}}}stanza-id")
        ]
        origin_ids = [
            entry.get("id", "")
            for entry in stanza.findall(f"{{{SID_NAMESPACE}}}origin-id")
        ]
        self._record(
            {
                "bare": bare,
                "from": sender,
                "type": kind,
                "body": bodies[0] if len(bodies) == 1 else None,
                "bodies": bodies,
                "oob_url": url,
                "stanza_ids": stanza_ids,
                "origin_ids": origin_ids,
                "delayed": stanza.find("{urn:xmpp:delay}delay") is not None,
            }
        )

    async def wait_for(self, predicate, *, budget=20.0):
        """Return the first recorded stanza the predicate accepts."""
        async with asyncio.timeout(budget):

            async def poll():
                while True:
                    for entry in self.received:
                        if predicate(entry):
                            return entry
                    await asyncio.sleep(0.2)

            marker = await poll()
            return marker

    async def join_muc(self, room):
        from slixmpp import JID

        await self.client.plugin["xep_0045"].join_muc_wait(
            JID(room), self.nickname, maxstanzas=0, timeout=30
        )

    async def send_body(self, to, body, *, mtype="groupchat"):
        self.client.send_message(mto=to, mbody=body, mtype=mtype)

    async def send_oob(self, to, url, *, mtype="groupchat"):
        """Send one XEP-0066 out-of-band reference with a caption body.

        The body carries the URL, the convention real clients follow; the
        adapter decides the event kind from the reference before body
        rules, so the caption never relays as text either way.
        """
        # B405: this builds our own outgoing stanza extension; no
        # untrusted XML is parsed here (the SDK owns wire parsing).
        from xml.etree.ElementTree import SubElement  # nosec B405

        message = self.client.make_message(mto=to, mbody=url, mtype=mtype)
        oob = SubElement(message.xml, f"{{{OOB_NAMESPACE}}}x")
        SubElement(oob, f"{{{OOB_NAMESPACE}}}url").text = url
        self.client.send_raw(str(message))

    async def room_features(self, room):
        from slixmpp import JID

        info = await self.client.plugin["xep_0030"].get_info(jid=JID(room))
        return set(info["disco_info"]["features"])

    async def request_upload_slot(self, filename, size, content_type):
        """Register one XEP-0363 slot and return its put/get wire shape.

        The slot response is read as raw XML on purpose: the campaign
        verifies the server's own <put>/<get> shape in the
        ``urn:xmpp:http:upload:0`` namespace — the exact contract slixmpp
        1.18's uploader consumes — and that both URLs stay on the
        preallocated host mapping before any byte moves.
        """
        from slixmpp import JID

        plugin = self.client.plugin["xep_0363"]
        info_iq = await plugin.find_upload_service()
        if info_iq is None:
            raise RuntimeError("the upload service was not advertised")
        service = info_iq["from"]
        iq = await plugin.request_slot(
            JID(service), filename, size, content_type, timeout=20
        )
        slot = iq["http_upload_slot"]
        put_url = slot["put"]["url"]
        get_url = slot["get"]["url"]
        headers = {header["name"]: header["value"] for header in slot["put"]["headers"]}
        return {
            "service": str(service),
            "put": put_url,
            "get": get_url,
            "headers": headers,
        }

    async def put_upload(self, slot, data):
        from aiohttp import ClientSession

        # The same request shape slixmpp's own uploader sends: an explicit
        # Content-Length, the slot's Authorization header, no chunking —
        # a bounded byte string, never a stream the server must guess.
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
            **slot["headers"],
        }
        async with ClientSession() as session:
            async with session.put(slot["put"], data=data, headers=headers) as response:
                if response.status >= 400:
                    raise RuntimeError(
                        f"the upload PUT returned HTTP {response.status}"
                    )

    async def fetch_bytes(self, url):
        from aiohttp import ClientSession

        async with ClientSession() as session:
            async with session.get(url) as response:
                if response.status >= 400:
                    raise RuntimeError(
                        f"the upload GET returned HTTP {response.status}"
                    )
                return await response.read()

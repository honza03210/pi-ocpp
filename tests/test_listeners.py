"""The extra OCPP listeners: plain ws:// on more ports, and wss:// with a certificate.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import shutil
import ssl
import subprocess
import unittest
from pathlib import Path

from websockets.asyncio.client import connect

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import Config, ConfigError, start_ocpp  # noqa: E402


class PortSettingTests(unittest.TestCase):

    def test_port_lists(self):
        cfg = Config.from_env({"OCPP_EXTRA_PORTS": "80", "OCPP_TLS_PORTS": " 443, 9443 ", "UI_PASSWORD": "x"})
        self.assertEqual((cfg.ocpp_extra_ports, cfg.ocpp_tls_ports), ([80], [443, 9443]))
        self.assertEqual(Config.from_env({"UI_PASSWORD": "x"}).ocpp_tls_ports, [])
        with self.assertRaises(ConfigError):
            Config.from_env({"OCPP_TLS_PORTS": "443,https"})
        with self.assertRaises(ConfigError):
            Config.from_env({"OCPP_EXTRA_PORTS": "70000"})


@unittest.skipUnless(shutil.which("openssl"), "needs openssl to make a certificate")
class ListenerTests(SimTestCase):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        tmp = Path(self.tmp.name)
        self.cert, self.key = str(tmp / "cert.pem"), str(tmp / "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=test", "-keyout", self.key, "-out", self.cert],
                       check=True, capture_output=True)

    async def listen(self, **cfg):
        cs = await self.start_server(ocpp_host="127.0.0.1", **cfg)
        servers = await start_ocpp(cs, cs.cfg)
        for server in servers:
            self.addAsyncCleanup(server.wait_closed)
            self.addCleanup(server.close)
        return [server.sockets[0].getsockname()[1] for server in servers]

    async def test_a_charger_connects_over_wss_with_a_self_signed_certificate(self):
        free = await self.free_port()
        ports = await self.listen(ocpp_port=0, ocpp_tls_ports=[free], tls_cert=self.cert, tls_key=self.key)
        self.assertEqual(len(ports), 2)
        client = ssl.create_default_context()
        client.check_hostname, client.verify_mode = False, ssl.CERT_NONE   # like most chargers
        ws = await connect(f"wss://127.0.0.1:{free}/{CID}", subprotocols=["ocpp1.6"], ssl=client)
        self.sockets.append(ws)
        await eventually(lambda: CID in self.cs.chargers, what="charger registered over wss")

    async def test_a_charger_that_never_answers_pings_stays_connected(self):
        free = await self.free_port()
        await self.listen(ocpp_port=0, ocpp_extra_ports=[free])
        ws = await connect(f"ws://127.0.0.1:{free}/{CID}", subprotocols=["ocpp1.6"])
        self.sockets.append(ws)
        await eventually(lambda: CID in self.cs.chargers, what="registered")
        server_side = next(iter(self.cs.chargers.values()))._connection
        self.assertIsNone(server_side.ping_timeout)

    async def test_a_missing_certificate_only_turns_wss_off(self):
        ports = await self.listen(ocpp_port=0, ocpp_tls_ports=[await self.free_port()],
                                  tls_cert="/nonexistent/cert.pem", tls_key=self.key)
        self.assertEqual(len(ports), 1)

    async def test_an_extra_plain_port(self):
        free = await self.free_port()
        await self.listen(ocpp_port=0, ocpp_extra_ports=[free])
        ws = await connect(f"ws://127.0.0.1:{free}/{CID}", subprotocols=["ocpp1.6"])
        self.sockets.append(ws)
        await eventually(lambda: CID in self.cs.chargers, what="charger registered on the extra port")

    @staticmethod
    async def free_port() -> int:
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


if __name__ == "__main__":
    unittest.main()

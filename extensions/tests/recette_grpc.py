"""Contrôle du client gRPC sur simulateur TLS de boucle locale. Aucun serveur Diode requis."""

import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import grpc

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import diode_read

query, reply = diode_read.messages()


def page(q, context):
    assert dict(context.invocation_metadata())["authorization"] == "Bearer simulated"
    result = reply(next_page_token="" if q.page_token else "second")
    item = result.deviations.add(
        id="second" if q.page_token else "first",
        source="fixture",
        state=2,
        object_type="ipam.ipaddress",
    )
    item.entity.port.device.name = "switch-a"
    item.entity.port.device.serial = "fixture-a"
    item.entity.port.name = "eth1"
    item.entity.port.native.vid = 17
    item.entity.port.native.name = "Bleu"
    item.changes.add(
        object_type="ipam.ipaddress", object_primary_value="192.0.2.1/32", change_type="create"
    )
    return result


with tempfile.TemporaryDirectory() as d:
    cert = Path(d) / "cert"
    key = Path(d) / "key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
        capture_output=True,
    )
    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    svc = grpc.method_handlers_generic_handler(
        "diode/diode.v1.ReconcilerService",
        {
            "RetrieveDeviations": grpc.unary_unary_rpc_method_handler(
                page,
                request_deserializer=query.FromString,
                response_serializer=reply.SerializeToString,
            )
        },
    )
    server.add_generic_rpc_handlers((svc,))
    server.add_secure_port(
        "127.0.0.1:18443", grpc.ssl_server_credentials([(key.read_bytes(), cert.read_bytes())])
    )
    server.start()
    try:
        assert len(diode_read.fetch("simulated", cert.read_bytes(), False)) == 1
        data = diode_read.fetch("simulated", cert.read_bytes(), True)
        assert [x["id"] for x in data] == ["first", "second"]
        assert all(
            x["state"] == "OPEN" and x["changes"][0]["identity"] == "192.0.2.1/32" for x in data
        )
        event = diode_read.fetch("simulated", cert.read_bytes(), "inventory")[0]
        assert event["facts"]["port"]["native"] == 17
        assert event["facts"]["port"]["device"]["serial"] == "fixture-a"
        print("Lecture gRPC simulée, TLS, authentification et pagination OK")
    finally:
        server.stop(0).wait()

"""Lecture gRPC de la projection des écarts définie par diode/v1/reconciler.proto (2.4.2)."""

import json
import sys

import grpc
from google.protobuf import descriptor_pb2 as desc
from google.protobuf import descriptor_pool, message_factory

STATES = {
    0: "STATE_UNSPECIFIED",
    1: "QUEUED",
    2: "OPEN",
    3: "APPLIED",
    4: "FAILED",
    5: "NO_CHANGES",
    6: "IGNORED",
    7: "ERRORED",
    8: "APPLYING",
}


def messages():
    # Champs inconnus ignorés, y compris les grosses entités brutes et les secrets potentiels.
    file = desc.FileDescriptorProto(
        name="inventory_read.proto", package="inventory", syntax="proto3"
    )

    def schema(name, fields):
        message = file.message_type.add(name=name)
        for key, num, typ, repeated in fields:
            field = message.field.add(name=key, number=num, label=3 if repeated else 1)
            if isinstance(typ, str):
                field.type = 11
                field.type_name = ".inventory." + typ
            else:
                field.type = typ

    # Projection limitée de ingester.proto. Aucun commentaire, secret, champ libre de métadonnées.
    schema("Mac", [("address", 1, 9, False)])
    schema("Model", [("model", 3, 9, False)])
    schema("Device", [("name", 1, 9, False), ("serial", 6, 9, False), ("model", 2, "Model", False)])
    schema("Vlan", [("vid", 3, 3, False), ("name", 4, 9, False)])
    schema(
        "Port",
        [
            ("device", 1, "Device", False),
            ("name", 3, 9, False),
            ("type", 5, 9, False),
            ("lag", 9, "Port", False),
            ("mtu", 10, 3, False),
            ("mac", 11, "Mac", False),
            ("speed", 12, 3, False),
            ("native", 25, "Vlan", False),
            ("trunks", 33, "Vlan", True),
        ],
    )
    schema("End", [("port", 35, "Port", False)])
    schema("Cable", [("a", 2, "End", True), ("b", 3, "End", True)])
    schema("Ip", [("address", 1, 9, False), ("port", 7, "Port", False)])
    schema(
        "Entity",
        [
            ("device", 22, "Device", False),
            ("port", 36, "Port", False),
            ("ip", 31, "Ip", False),
            ("cable", 5, "Cable", False),
        ],
    )
    schema("Query", [("page_size", 1, 5, False), ("page_token", 2, 9, False)])
    schema(
        "Change",
        [
            ("object_type", 2, 9, False),
            ("object_primary_value", 3, 9, False),
            ("change_type", 4, 9, False),
        ],
    )
    schema(
        "Deviation",
        [
            ("id", 1, 9, False),
            ("ingestion_ts", 2, 3, False),
            ("source", 5, 9, False),
            ("state", 6, 5, False),
            ("object_type", 7, 9, False),
            ("entity", 9, "Entity", False),
            ("changes", 11, "Change", True),
        ],
    )
    schema("Reply", [("deviations", 1, "Deviation", True), ("next_page_token", 2, 9, False)])
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return [
        message_factory.GetMessageClass(pool.FindMessageTypeByName("inventory." + n))
        for n in ("Query", "Reply")
    ]


def projection(e):
    def device(d):
        return dict(name=d.name, serial=d.serial, model=d.model.model)

    def port(p):
        return dict(device=device(p.device), name=p.name)

    if e.HasField("device"):
        return {"device": device(e.device)}
    if e.HasField("port"):
        p = e.port
        return {
            "port": port(p)
            | dict(
                type=p.type,
                lag=p.lag.name,
                mtu=p.mtu,
                mac=p.mac.address,
                speed=p.speed,
                native=p.native.vid,
                trunks=[v.vid for v in p.trunks],
                vlans={str(v.vid): v.name for v in [p.native, *p.trunks] if v.vid and v.name},
            )
        }
    if e.HasField("cable") and len(e.cable.a) == len(e.cable.b) == 1:
        return {"link": [port(e.cable.a[0].port), port(e.cable.b[0].port)]}
    if e.HasField("ip"):
        return {"address": e.ip.address, "mac": e.ip.port.mac.address}
    return {}


def fetch(token, cert, report):
    query, reply = messages()
    with grpc.secure_channel("localhost:18443", grpc.ssl_channel_credentials(cert)) as channel:
        rpc = channel.unary_unary(
            "/diode/diode.v1.ReconcilerService/RetrieveDeviations",
            request_serializer=query.SerializeToString,
            response_deserializer=reply.FromString,
        )
        cursor = ""
        result = []
        seen = set()
        while True:
            data = rpc(
                query(page_size=100 if report else 1, page_token=cursor),
                metadata=(("authorization", "Bearer " + token),),
                timeout=15,
            )
            for item in data.deviations:
                result.append(
                    {
                        **({"facts": projection(item.entity)} if report == "inventory" else {}),
                        "id": item.id,
                        "ts": item.ingestion_ts,
                        "state": STATES.get(item.state, str(item.state)),
                        "source": item.source,
                        "object_type": item.object_type,
                        "changes": [
                            {
                                "type": v.object_type,
                                "identity": v.object_primary_value,
                                "action": v.change_type,
                            }
                            for v in item.changes
                        ],
                    }
                )
            cursor = data.next_page_token
            if not report or not cursor:
                return result
            if cursor in seen or len(result) > 100000:
                raise ValueError("Pagination Diode invalide ou trop volumineuse")
            seen.add(cursor)


if __name__ == "__main__":
    data = json.load(sys.stdin)
    print(json.dumps(fetch(data["token"], data["cert"].encode(), data["report"])))

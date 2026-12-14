import os

from django.db import connection

if not (
    os.environ.get("LAB_DISPOSABLE") == "1"
    and connection.settings_dict["NAME"].startswith("lab")
    and connection.settings_dict["HOST"] == "127.0.0.1"
):
    raise RuntimeError("Base de laboratoire requise")
from dcim.models import (
    Cable,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Manufacturer,
    Site,
)
from django.contrib.contenttypes.models import ContentType
from extras.models import CustomField
from ipam.models import VRF, IPAddress
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

site = Site.objects.create(name="Recette", slug="recette")
role = DeviceRole.objects.create(name="Routeur", slug="routeur")
m = Manufacturer.objects.create(name="Test", slug="test")
t = DeviceType.objects.create(manufacturer=m, model="Test", slug="test")
device = Device.objects.create(name="core-test", device_type=t, role=role, site=site)
a = Interface.objects.create(device=device, name="p1", type="1000base-t")
b = Interface.objects.create(device=device, name="p2", type="1000base-t")
cable = Cable(a_terminations=[a], b_terminations=[b])
cable.save()
ct = ClusterType.objects.create(name="PVE", slug="pve")
cl = Cluster.objects.create(name="Recette", type=ct)
vm = VirtualMachine.objects.create(name="manuel", cluster=cl, description="saisie manuelle")
vif = VMInterface.objects.create(virtual_machine=vm, name="eth0")
vrf = VRF.objects.create(name="gestion", rd="65000:1")
ip = IPAddress.objects.create(address="192.0.2.21/24", vrf=vrf, assigned_object=vif)
cf = CustomField.objects.create(name="proprietaire_local", type="text")
cf.object_types.add(ContentType.objects.get_for_model(vm))
vm.custom_field_data = {"proprietaire_local": "DSI"}
vm.save()

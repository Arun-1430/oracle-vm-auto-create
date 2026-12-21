import os
import time
import tempfile
import oci

INSTANCE_NAME = "market-data-engine-a1"
VOLUME_NAME = "market-data-storage-150gb"
REGION = "ap-mumbai-1"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12
BOOT_VOLUME_GB = 50
DATA_VOLUME_GB = 150
RETRYABLE_CODES = ("OutOfHostCapacity", "InsufficientCapacity")
MAX_PROVISION_ROUNDS = 10
PROVISION_RETRY_SECONDS = 45
MAX_VM_WAIT_ATTEMPTS = 30
MAX_VOLUME_WAIT_ATTEMPTS = 30
WAIT_SECONDS = 20

def is_capacity_error(error):
    msg = (error.message or "").lower()
    return error.code in RETRYABLE_CODES or "out of host capacity" in msg or "insufficient capacity" in msg

def is_rate_limit_error(error):
    return error.status == 429 or error.code == "TooManyRequests"

def attach_data_volume(compute, block, compartment, ad, vm_id):
    volumes = block.list_volumes(compartment_id=compartment, availability_domain=ad).data
    vol = next((v for v in volumes if v.display_name == VOLUME_NAME), None)
    if vol is None:
        print("Creating 150 GB data volume...")
        vol = block.create_volume(oci.core.models.CreateVolumeDetails(
            availability_domain=ad, compartment_id=compartment,
            display_name=VOLUME_NAME, size_in_gbs=DATA_VOLUME_GB
        )).data
    elif vol.size_in_gbs != DATA_VOLUME_GB:
        raise RuntimeError("Existing volume size does not match 150 GB.")
    for _ in range(MAX_VOLUME_WAIT_ATTEMPTS):
        vol = block.get_volume(vol.id).data
        print("Volume state:", vol.lifecycle_state)
        if vol.lifecycle_state == "AVAILABLE":
            break
        if vol.lifecycle_state == "FAULTY":
            raise RuntimeError("Block volume is faulty.")
        time.sleep(WAIT_SECONDS)
    else:
        print("Block volume still provisioning.")
        return None
    attachments = compute.list_volume_attachments(
        compartment_id=compartment, availability_domain=ad, instance_id=vm_id
    ).data
    if not any(a.volume_id == vol.id and a.lifecycle_state in ("ATTACHED", "ATTACHING") for a in attachments):
        print("Attaching data volume...")
        compute.attach_volume(oci.core.models.AttachVolumeDetails(
            instance_id=vm_id, volume_id=vol.id, type="paravirtualized", display_name=VOLUME_NAME
        ))
    return vol

def run_provisioning(config):
    compartment = os.environ["OCI_COMPARTMENT"]
    subnet = os.environ["OCI_SUBNET"]
    image = os.environ["OCI_IMAGE"]
    ssh_key = os.environ["OCI_SSH_PUBLIC_KEY"]
    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    block = oci.core.BlockstorageClient(config)

    ads = identity.list_availability_domains(compartment_id=config["tenancy"]).data
    if not ads:
        raise RuntimeError("No availability domains found.")

    instances = compute.list_instances(compartment_id=compartment, display_name=INSTANCE_NAME).data
    vm, ad, terminated = None, None, False
    for existing in instances:
        if existing.lifecycle_state == "TERMINATED":
            terminated = True
            continue
        vm, ad = existing, existing.availability_domain
        break
    if vm is None and terminated:
        raise RuntimeError("A terminated instance with this name exists.")

    if vm is None:
        for r in range(1, MAX_PROVISION_ROUNDS + 1):
            print(f"\n--- Round {r} of {MAX_PROVISION_ROUNDS} ---")
            for idx, domain in enumerate(ads, 1):
                print(f"Trying AD {idx}/{len(ads)}: {domain.name}")
                try:
                    details = oci.core.models.LaunchInstanceDetails(
                        availability_domain=domain.name, compartment_id=compartment,
                        display_name=INSTANCE_NAME, shape=SHAPE,
                        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEMORY_GB),
                        source_details=oci.core.models.InstanceSourceViaImageDetails(
                            source_type="image", image_id=image, boot_volume_size_in_gbs=BOOT_VOLUME_GB
                        ),
                        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
                        metadata={"ssh_authorized_keys": ssh_key}
                    )
                    vm = compute.launch_instance(details).data
                    ad = domain.name
                    print("A1 INSTANCE REQUEST ACCEPTED! VM OCID:", vm.id)
                    break
                except oci.exceptions.ServiceError as e:
                    if is_capacity_error(e):
                        print(f"Capacity unavailable: {e.message}")
                        continue
                    if is_rate_limit_error(e):
                        print("Rate limited (429). Sleeping extra 45s...")
                        time.sleep(45)
                        continue
                    raise
            if vm is not None:
                break
            if r < MAX_PROVISION_ROUNDS:
                print(f"Waiting {PROVISION_RETRY_SECONDS}s before next round...")
                time.sleep(PROVISION_RETRY_SECONDS)
        if vm is None:
            print("No A1 capacity available in this cycle.")
            return

    for _ in range(MAX_VM_WAIT_ATTEMPTS):
        vm = compute.get_instance(vm.id).data
        print("VM state:", vm.lifecycle_state)
        if vm.lifecycle_state == "RUNNING":
            break
        if vm.lifecycle_state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError("VM entered state: " + vm.lifecycle_state)
        time.sleep(WAIT_SECONDS)
    else:
        print("VM still provisioning.")
        return

    vol = attach_data_volume(compute, block, compartment, ad, vm.id)
    if vol:
        print(f"DONE! VM: {vm.id} | Volume: {vol.id} ({vol.size_in_gbs} GB)")

def main():
    key_file = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write(os.environ["OCI_PRIVATE_KEY"])
            key_file = f.name
        os.chmod(key_file, 0o600)
        config = {
            "user": os.environ["OCI_USER"],
            "fingerprint": os.environ["OCI_FINGERPRINT"],
            "tenancy": os.environ["OCI_TENANCY"],
            "region": REGION,
            "key_file": key_file,
        }
        run_provisioning(config)
    except oci.exceptions.ServiceError as e:
        if is_capacity_error(e):
            print("Oracle host capacity unavailable.")
        else:
            print(f"OCI API error: {e.code} ({e.status}) - {e.message}")
            raise
    finally:
        if key_file and os.path.exists(key_file):
            os.remove(key_file)

if __name__ == "__main__":
    main()

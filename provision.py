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
    message = (error.message or "").lower()
    return (
        error.code in RETRYABLE_CODES
        or "out of host capacity" in message
        or "insufficient capacity" in message
    )

def is_rate_limit_error(error):
    return error.status == 429 or error.code == "TooManyRequests"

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
        print("Region:", REGION)
        print("Available ADs:", len(ads))
        for index, domain in enumerate(ads, 1):
            print("AD", index, ":", domain.name)
        instances = compute.list_instances(compartment_id=compartment, display_name=INSTANCE_NAME).data
        vm = None
        ad = None
        terminated_found = False
        for existing in instances:
            if existing.lifecycle_state == "TERMINATED":
                terminated_found = True
                continue
            print("Existing instance found:", existing.id, existing.lifecycle_state)
            vm = existing
            ad = existing.availability_domain
            break
        if vm is None and terminated_found:
            raise RuntimeError("A terminated instance with this name exists. Review it before provisioning again.")
        if vm is None:
            print("===================================")
            print("STARTING MULTI-ROUND A1 PROVISIONING")
            print("===================================")
            for round_num in range(1, MAX_PROVISION_ROUNDS + 1):
                print(f"\n--- Round {round_num} of {MAX_PROVISION_ROUNDS} ---")
                for index, domain in enumerate(ads, 1):
                    current_ad = domain.name
                    print(f"Trying AD {index}/{len(ads)}: {current_ad}")
                    try:
                        details = oci.core.models.LaunchInstanceDetails(
                            availability_domain=current_ad,
                            compartment_id=compartment,
                            display_name=INSTANCE_NAME,
                            shape=SHAPE,
                            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                                ocpus=OCPUS,
                                memory_in_gbs=MEMORY_GB
                            ),
                            source_details=oci.core.models.InstanceSourceViaImageDetails(
                                source_type="image",
                                image_id=image,
                                boot_volume_size_in_gbs=BOOT_VOLUME_GB
                            ),
                            create_vnic_details=oci.core.models.CreateVnicDetails(
                                subnet_id=subnet,
                                assign_public_ip=True
                            ),
                            metadata={"ssh_authorized_keys": ssh_key}
                        )
                        response = compute.launch_instance(details)
                        vm = response.data
                        ad = current_ad
                        print("===================================")
                        print("A1 INSTANCE REQUEST ACCEPTED")
                        print("===================================")
                        print("VM OCID:", vm.id)
                        print("Availability domain:", ad)
                        break
                    except oci.exceptions.ServiceError as e:
                        if is_capacity_error(e):
                            print(f"Capacity unavailable in {current_ad}: {e.message}")
                            continue
                        elif is_rate_limit_error(e):
                            print("Rate limited (429). Sleeping extra 45s...")
                            time.sleep(45)
                            continue
                        raise
                if vm is not None:
                    break
                if round_num < MAX_PROVISION_ROUNDS:
                    print(f"Waiting {PROVISION_RETRY_SECONDS}s before next round...")
                    time.sleep(PROVISION_RETRY_SECONDS)
            if vm is None:
                print("===================================")
                print("NO A1 CAPACITY AVAILABLE IN THIS CYCLE")
                print("===================================")
                print(f"Completed {MAX_PROVISION_ROUNDS} rounds across Mumbai.")
                print("Next retry will happen in the next scheduled workflow.")
                return
        else:
            print("Reusing existing VM.")
            print("VM OCID:", vm.id)
            print("Availability domain:", ad)
        print("Waiting for VM to become RUNNING...")
        for attempt in range(MAX_VM_WAIT_ATTEMPTS):
            vm = compute.get_instance(vm.id).data
            print("VM state:", vm.lifecycle_state)
            if vm.lifecycle_state == "RUNNING":
                break
            if vm.lifecycle_state in ("TERMINATED", "TERMINATING"):
                raise RuntimeError("VM entered state: " + vm.lifecycle_state)
            time.sleep(WAIT_SECONDS)
        else:
            print("VM is still provisioning. Check Oracle Console.")
            return
        volumes = block.list_volumes(compartment_id=compartment, availability_domain=ad).data
        data_volume = next((volume for volume in volumes if volume.display_name == VOLUME_NAME), None)
        if data_volume is None:
            print("Creating 150 GB data volume...")
            volume_details = oci.core.models.CreateVolumeDetails(
                availability_domain=ad,
                compartment_id=compartment,
                display_name=VOLUME_NAME,
                size_in_gbs=DATA_VOLUME_GB
            )
            response = block.create_volume(volume_details)
            data_volume = response.data
            print("Volume creation submitted:", data_volume.id)
        else:
            print("Existing data volume found:", data_volume.id)
            if data_volume.size_in_gbs != DATA_VOLUME_GB:
                raise RuntimeError("Existing volume size does not match the expected 150 GB.")
        print("Waiting for data volume...")
        for attempt in range(MAX_VOLUME_WAIT_ATTEMPTS):
            data_volume = block.get_volume(data_volume.id).data
            print("Volume state:", data_volume.lifecycle_state)
            if data_volume.lifecycle_state == "AVAILABLE":
                break
            if data_volume.lifecycle_state == "FAULTY":
                raise RuntimeError("Block volume is faulty.")
            time.sleep(WAIT_SECONDS)
        else:
            print("Block volume is still provisioning.")
            return
        attachments = compute.list_volume_attachments(
            compartment_id=compartment,
            availability_domain=ad,
            instance_id=vm.id
        ).data
        attached = any(
            attachment.volume_id == data_volume.id
            and attachment.lifecycle_state in ("ATTACHED", "ATTACHING")
            for attachment in attachments
        )
        if not attached:
            print("Attaching data volume...")
            attachment_details = oci.core.models.AttachVolumeDetails(
                instance_id=vm.id,
                volume_id=data_volume.id,
                type="paravirtualized",
                display_name=VOLUME_NAME
            )
            attachment = compute.attach_volume(attachment_details).data
            print("Attachment submitted:", attachment.id)
        else:
            print("Data volume already attached.")
        print("===================================")
        print("PROVISIONING REQUESTS COMPLETED")
        print("===================================")
        print("VM OCID:", vm.id)
        print("VM state:", vm.lifecycle_state)
        print("Availability domain:", ad)
        print("Data volume OCID:", data_volume.id)
        print("Data volume size:", data_volume.size_in_gbs, "GB")
        print("OCPUs:", OCPUS)
        print("RAM:", MEMORY_GB, "GB")
        print("Boot volume:", BOOT_VOLUME_GB, "GB")
        print("Data volume:", DATA_VOLUME_GB, "GB")
        print("Total storage:", BOOT_VOLUME_GB + DATA_VOLUME_GB, "GB")
        print("Next: Format and mount data volume.")
    except oci.exceptions.ServiceError as e:
        if is_capacity_error(e):
            print("Oracle host capacity unavailable.")
            print("Retry during the next scheduled workflow.")
        else:
            print("OCI API error:", e.code)
            print("HTTP status:", e.status)
            print("Message:", e.message)
            raise
    finally:

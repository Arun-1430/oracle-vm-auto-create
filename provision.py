
import os
import time
import tempfile
import oci

# ==========================================
# INSTANCE CONFIGURATION
# ==========================================

INSTANCE_NAME = "websocket-backend-a1"
VOLUME_NAME = "websocket-a1-data-vol"

SHAPE = "VM.Standard.A1.Flex"

OCPUS = 2
MEMORY_GB = 12

BOOT_VOLUME_GB = 50
DATA_VOLUME_GB = 100

RETRYABLE_CODES = (
    "OutOfHostCapacity",
    "InsufficientCapacity"
)

MAX_PROVISION_ROUNDS = 4
PROVISION_RETRY_SECONDS = 95

MAX_VM_WAIT_ATTEMPTS = 30
MAX_VOLUME_WAIT_ATTEMPTS = 30

WAIT_SECONDS = 20


# ==========================================
# ERROR HANDLING
# ==========================================

def is_capacity_error(error):
    msg = (error.message or "").lower()

    return (
        error.code in RETRYABLE_CODES
        or "out of host capacity" in msg
        or "insufficient capacity" in msg
    )


def is_rate_limit_error(error):
    return (
        error.status == 429
        or error.code == "TooManyRequests"
    )


# ==========================================
# DATA VOLUME
# ==========================================

def attach_data_volume(
    compute,
    block,
    compartment,
    ad,
    vm_id
):

    if DATA_VOLUME_GB <= 0:
        return None

    volumes = block.list_volumes(
        compartment_id=compartment,
        availability_domain=ad
    ).data

    vol = next(
        (
            v for v in volumes
            if v.display_name == VOLUME_NAME
            and v.lifecycle_state != "TERMINATED"
        ),
        None
    )

    if vol is None:

        print(f"Creating {DATA_VOLUME_GB} GB data volume...")

        vol = block.create_volume(
            oci.core.models.CreateVolumeDetails(
                availability_domain=ad,
                compartment_id=compartment,
                display_name=VOLUME_NAME,
                size_in_gbs=DATA_VOLUME_GB
            )
        ).data

    elif vol.size_in_gbs != DATA_VOLUME_GB:

        raise RuntimeError(
            f"Existing volume size ({vol.size_in_gbs} GB) "
            f"does not match {DATA_VOLUME_GB} GB."
        )

    # Wait for volume availability
    for _ in range(MAX_VOLUME_WAIT_ATTEMPTS):

        vol = block.get_volume(vol.id).data

        print("Volume state:", vol.lifecycle_state)

        if vol.lifecycle_state == "AVAILABLE":
            break

        if vol.lifecycle_state == "FAULTY":
            raise RuntimeError("Block volume is faulty.")

        time.sleep(WAIT_SECONDS)

    else:

        raise RuntimeError(
            "Data volume did not become AVAILABLE in time."
        )

    # Check existing attachments
    attachments = compute.list_volume_attachments(
        compartment_id=compartment,
        availability_domain=ad,
        instance_id=vm_id
    ).data

    attachment = next(
        (
            a for a in attachments
            if a.volume_id == vol.id
            and a.lifecycle_state != "DETACHED"
        ),
        None
    )

    if attachment is None:

        print("Attaching 100 GB data volume...")

        attachment = compute.attach_volume(
            oci.core.models.AttachVolumeDetails(
                instance_id=vm_id,
                volume_id=vol.id,
                type="paravirtualized",
                display_name=VOLUME_NAME
            )
        ).data

    # Wait for attachment
    for _ in range(MAX_VOLUME_WAIT_ATTEMPTS):

        attachment = compute.get_volume_attachment(
            attachment.id
        ).data

        print("Attachment state:", attachment.lifecycle_state)

        if attachment.lifecycle_state == "ATTACHED":
            print("100 GB data volume successfully attached.")
            break

        if attachment.lifecycle_state == "DETACHED":
            raise RuntimeError("Volume attachment failed.")

        time.sleep(WAIT_SECONDS)

    else:

        raise RuntimeError(
            "Volume attachment did not complete in time."
        )

    return vol


# ==========================================
# PROVISION INSTANCE
# ==========================================

def run_provisioning(config):

    compartment = os.environ["OCI_COMPARTMENT"].strip()
    subnet = os.environ["OCI_SUBNET"].strip()
    image = os.environ["OCI_IMAGE"].strip()
    ssh_key = os.environ["OCI_SSH_PUBLIC_KEY"].strip()

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    block = oci.core.BlockstorageClient(config)

    # Get availability domains
    ads = identity.list_availability_domains(
        compartment_id=config["tenancy"]
    ).data

    if not ads:
        raise RuntimeError("No availability domains found.")

    # Check for existing instance
    instances = compute.list_instances(
        compartment_id=compartment,
        display_name=INSTANCE_NAME
    ).data

    vm, ad = None, None

    for existing in instances:

        if existing.lifecycle_state in (
            "TERMINATED",
            "TERMINATING"
        ):
            continue

        vm = existing
        ad = existing.availability_domain

        print(
            f"Found existing instance: "
            f"{vm.id} ({vm.lifecycle_state})"
        )

        # Verify existing shape configuration
        if vm.shape != SHAPE:
            raise RuntimeError(
                f"Existing instance has unexpected shape: {vm.shape}"
            )

        if vm.shape_config:
            actual_ocpus = vm.shape_config.ocpus
            actual_memory = vm.shape_config.memory_in_gbs

            if (
                actual_ocpus != OCPUS
                or actual_memory != MEMORY_GB
            ):
                raise RuntimeError(
                    "Existing instance configuration does not match "
                    f"requested {OCPUS} OCPU / {MEMORY_GB} GB RAM. "
                    "No automatic resizing performed."
                )

        break

    # ======================================
    # CREATE IF NOT FOUND
    # ======================================

    if vm is None:

        for r in range(1, MAX_PROVISION_ROUNDS + 1):

            print(
                f"\n--- Round {r}/{MAX_PROVISION_ROUNDS} ---"
            )

            for idx, domain in enumerate(ads, 1):

                print(
                    f"Trying AD {idx}/{len(ads)}: "
                    f"{domain.name}"
                )

                try:

                    details = (
                        oci.core.models.LaunchInstanceDetails(

                            availability_domain=domain.name,

                            compartment_id=compartment,

                            display_name=INSTANCE_NAME,

                            shape=SHAPE,

                            # A1 FLEX CONFIGURATION
                            shape_config=(
                                oci.core.models
                                .LaunchInstanceShapeConfigDetails(
                                    ocpus=OCPUS,
                                    memory_in_gbs=MEMORY_GB
                                )
                            ),

                            # UBUNTU 24.04 ARM64 IMAGE
                            source_details=(
                                oci.core.models
                                .InstanceSourceViaImageDetails(
                                    source_type="image",
                                    image_id=image,
                                    boot_volume_size_in_gbs=BOOT_VOLUME_GB
                                )
                            ),

                            # NETWORK CONFIGURATION
                            create_vnic_details=(
                                oci.core.models.CreateVnicDetails(
                                    subnet_id=subnet,
                                    assign_public_ip=True
                                )
                            ),

                            metadata={
                                "ssh_authorized_keys": ssh_key
                            }
                        )
                    )

                    vm = compute.launch_instance(
                        details
                    ).data

                    ad = domain.name

                    print("A1 FLEX INSTANCE REQUEST ACCEPTED!")
                    print("VM OCID:", vm.id)

                    break

                except oci.exceptions.ServiceError as e:

                    if is_capacity_error(e):

                        print(
                            "Capacity unavailable:",
                            e.message
                        )

                        continue

                    if is_rate_limit_error(e):

                        print(
                            "Rate limited. Sleeping 60 seconds..."
                        )

                        time.sleep(60)
                        continue

                    raise

            if vm is not None:
                break

            if r < MAX_PROVISION_ROUNDS:

                print(
                    f"Waiting {PROVISION_RETRY_SECONDS}s..."
                )

                time.sleep(PROVISION_RETRY_SECONDS)

        if vm is None:

            print(
                "No A1 capacity available. "
                "Will retry on next workflow run."
            )

            return

    # ======================================
    # WAIT FOR INSTANCE
    # ======================================

    for _ in range(MAX_VM_WAIT_ATTEMPTS):

        vm = compute.get_instance(vm.id).data

        print("VM state:", vm.lifecycle_state)

        if vm.lifecycle_state == "RUNNING":
            break

        if vm.lifecycle_state in (
            "TERMINATED",
            "TERMINATING",
            "FAULTY"
        ):

            raise RuntimeError(
                "VM entered state: " + vm.lifecycle_state
            )

        time.sleep(WAIT_SECONDS)

    else:

        raise RuntimeError(
            "VM did not reach RUNNING state in time."
        )

    # ======================================
    # ATTACH 100 GB DATA VOLUME
    # ======================================

    vol = attach_data_volume(
        compute,
        block,
        compartment,
        ad,
        vm.id
    )

    print("\n========== PROVISIONING COMPLETE ==========")

    print("Instance OCID:", vm.id)
    print("Instance name:", INSTANCE_NAME)
    print("Shape:", SHAPE)
    print("OCPU:", OCPUS)
    print("RAM:", MEMORY_GB, "GB")
    print("Boot volume:", BOOT_VOLUME_GB, "GB")

    if vol:

        print("Data volume:", vol.id)
        print("Data volume size:", vol.size_in_gbs, "GB")

    print("===========================================")


# ==========================================
# MAIN
# ==========================================

def main():

    key_file = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            delete=False
        ) as f:

            f.write(
                os.environ["OCI_PRIVATE_KEY"].strip() + "\n"
            )

            key_file = f.name

        os.chmod(key_file, 0o600)

        config = {

            "user": os.environ["OCI_USER"].strip(),

            "fingerprint": os.environ[
                "OCI_FINGERPRINT"
            ].strip(),

            "tenancy": os.environ[
                "OCI_TENANCY"
            ].strip(),

            "region": os.environ.get(
                "OCI_REGION",
                "ap-mumbai-1"
            ).strip(),

            "key_file": key_file,
        }

        run_provisioning(config)

    except oci.exceptions.ServiceError as e:

        if is_capacity_error(e):

            print("Oracle A1 host capacity unavailable.")

        else:

            print(
                f"OCI API error: "
                f"{e.code} ({e.status}) - {e.message}"
            )

            raise

    finally:

        if key_file and os.path.exists(key_file):
            os.remove(key_file)


if __name__ == "__main__":
    main()

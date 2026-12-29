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

# Always Free target
OCPUS = 1
MEMORY_GB = 6

# Storage
BOOT_VOLUME_GB = 50
DATA_VOLUME_GB = 90

FREE_STORAGE_LIMIT_GB = 200
STORAGE_SAFETY_MARGIN_GB = 10

# Retry configuration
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
# ENVIRONMENT VALIDATION
# ==========================================

def get_env(name):
    value = os.environ.get(name, "").strip()

    if not value:
        raise RuntimeError(
            f"Missing environment variable: {name}"
        )

    return value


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
# STORAGE VERIFICATION
# ==========================================

def check_storage_limit(
    block,
    compartment,
    ads,
    vm_exists
):

    total_boot = 0
    total_block = 0

    existing_data_volume = None

    for domain in ads:

        print("Checking storage:", domain.name)

        boot_volumes = oci.pagination.list_call_get_all_results(
            block.list_boot_volumes,
            compartment_id=compartment,
            availability_domain=domain.name
        ).data

        for volume in boot_volumes:
            if volume.lifecycle_state != "TERMINATED":
                total_boot += volume.size_in_gbs

        block_volumes = oci.pagination.list_call_get_all_results(
            block.list_volumes,
            compartment_id=compartment,
            availability_domain=domain.name
        ).data

        for volume in block_volumes:

            if volume.lifecycle_state == "TERMINATED":
                continue

            total_block += volume.size_in_gbs

            if volume.display_name == VOLUME_NAME:

                if existing_data_volume is not None:
                    raise RuntimeError(
                        "Multiple active data volumes found. "
                        "Manual verification required."
                    )

                existing_data_volume = volume

    current_usage = total_boot + total_block

    additional_boot = (
        0 if vm_exists else BOOT_VOLUME_GB
    )

    additional_data = (
        0 if existing_data_volume else DATA_VOLUME_GB
    )

    projected_usage = (
        current_usage
        + additional_boot
        + additional_data
    )

    effective_limit = (
        FREE_STORAGE_LIMIT_GB
        - STORAGE_SAFETY_MARGIN_GB
    )

    print("\n========== STORAGE CHECK ==========")
    print("Existing boot:", total_boot, "GB")
    print("Existing block:", total_block, "GB")
    print("Current usage:", current_usage, "GB")
    print("Additional boot:", additional_boot, "GB")
    print("Additional data:", additional_data, "GB")
    print("Projected usage:", projected_usage, "GB")
    print("Effective limit:", effective_limit, "GB")
    print("===================================\n")

    if existing_data_volume:
        if existing_data_volume.size_in_gbs != DATA_VOLUME_GB:
            raise RuntimeError(
                f"Existing data volume must be "
                f"{DATA_VOLUME_GB} GB."
            )

    if projected_usage > effective_limit:
        raise RuntimeError(
            "Storage protection activated. "
            f"Projected usage: {projected_usage} GB."
        )

    print("Storage check passed.")

    return existing_data_volume
    # ==========================================
# DATA VOLUME
# ==========================================

def attach_data_volume(
    compute,
    block,
    compartment,
    ad,
    vm_id,
    existing_volume=None
):

    if DATA_VOLUME_GB <= 0:
        return None

    vol = existing_volume

    if vol is None:

        volumes = oci.pagination.list_call_get_all_results(
            block.list_volumes,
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

    # Create volume if necessary
    if vol is None:

        print(f"Creating {DATA_VOLUME_GB} GB volume...")

        vol = block.create_volume(
            oci.core.models.CreateVolumeDetails(
                availability_domain=ad,
                compartment_id=compartment,
                display_name=VOLUME_NAME,
                size_in_gbs=DATA_VOLUME_GB
            )
        ).data

    if vol.size_in_gbs != DATA_VOLUME_GB:
        raise RuntimeError("Incorrect data volume size.")

    if vol.availability_domain != ad:
        raise RuntimeError(
            "Volume and VM availability domains differ."
        )

    # Wait for volume
    for attempt in range(MAX_VOLUME_WAIT_ATTEMPTS):

        vol = block.get_volume(vol.id).data

        print("Volume state:", vol.lifecycle_state)

        if vol.lifecycle_state == "AVAILABLE":
            break

        if vol.lifecycle_state in ("FAULTY", "TERMINATED"):
            raise RuntimeError(
                "Data volume entered state: "
                + vol.lifecycle_state
            )

        time.sleep(WAIT_SECONDS)

    else:
        raise RuntimeError(
            "Volume did not become AVAILABLE."
        )

    # Check attachments across the compartment
    attachments = oci.pagination.list_call_get_all_results(
        compute.list_volume_attachments,
        compartment_id=compartment,
        availability_domain=ad
    ).data

    for item in attachments:

        if (
            item.volume_id == vol.id
            and item.lifecycle_state not in (
                "DETACHED",
                "TERMINATED"
            )
        ):

            if item.instance_id != vm_id:
                raise RuntimeError(
                    "Volume already attached to another VM."
                )

    # Check current VM attachment
    vm_attachments = oci.pagination.list_call_get_all_results(
        compute.list_volume_attachments,
        compartment_id=compartment,
        availability_domain=ad,
        instance_id=vm_id
    ).data

    attachment = next(
        (
            a for a in vm_attachments
            if a.volume_id == vol.id
            and a.lifecycle_state not in (
                "DETACHED",
                "TERMINATED"
            )
        ),
        None
    )

    if attachment is None:

        print("Attaching data volume...")

        attachment = compute.attach_volume(
            oci.core.models.AttachVolumeDetails(
                instance_id=vm_id,
                volume_id=vol.id,
                type="paravirtualized",
                display_name=VOLUME_NAME
            )
        ).data

    # Wait for attachment
    for attempt in range(MAX_VOLUME_WAIT_ATTEMPTS):

        attachment = compute.get_volume_attachment(
            attachment.id
        ).data

        print("Attachment:", attachment.lifecycle_state)

        if attachment.lifecycle_state == "ATTACHED":
            print("Data volume attached successfully.")
            break

        if attachment.lifecycle_state in (
            "DETACHED",
            "TERMINATED"
        ):
            raise RuntimeError("Volume attachment failed.")

        time.sleep(WAIT_SECONDS)

    else:
        raise RuntimeError(
            "Volume attachment timed out."
        )

    return vol


# ==========================================
# INSTANCE VALIDATION
# ==========================================

def validate_existing_instance(vm):

    print("Validating existing instance...")

    if vm.shape != SHAPE:
        raise RuntimeError(
            f"Unexpected instance shape: {vm.shape}"
        )

    if vm.shape_config:

        if (
            vm.shape_config.ocpus != OCPUS
            or vm.shape_config.memory_in_gbs != MEMORY_GB
        ):
            raise RuntimeError(
                "Existing instance configuration differs "
                "from requested configuration. "
                "Automatic resizing disabled."
            )

    print("Existing instance validated.")
    # ==========================================
# PROVISION INSTANCE
# ==========================================

def run_provisioning(config):

    compartment = get_env("OCI_COMPARTMENT")
    subnet = get_env("OCI_SUBNET")
    image = get_env("OCI_IMAGE")
    ssh_key = get_env("OCI_SSH_PUBLIC_KEY")

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    block = oci.core.BlockstorageClient(config)

    print("OCI region:", config["region"])

    ads = identity.list_availability_domains(
        compartment_id=config["tenancy"]
    ).data

    if not ads:
        raise RuntimeError("No availability domains found.")

    # Find existing VM
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=compartment,
        display_name=INSTANCE_NAME
    ).data

    vm = None
    ad = None

    for existing in instances:

        if existing.lifecycle_state in (
            "TERMINATED",
            "TERMINATING"
        ):
            continue

        if vm is not None:
            raise RuntimeError(
                "Multiple active instances found."
            )

        vm = existing
        ad = existing.availability_domain

        print(
            "Found instance:",
            vm.id,
            vm.lifecycle_state
        )

        validate_existing_instance(vm)

    # Storage check
    existing_data_volume = check_storage_limit(
        block,
        compartment,
        ads,
        vm is not None
    )

    # ======================================
    # CREATE INSTANCE
    # ======================================

    if vm is None:

        for round_number in range(
            1,
            MAX_PROVISION_ROUNDS + 1
        ):

            print(
                f"\nRound {round_number}/"
                f"{MAX_PROVISION_ROUNDS}"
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

                            shape_config=(
                                oci.core.models
                                .LaunchInstanceShapeConfigDetails(
                                    ocpus=OCPUS,
                                    memory_in_gbs=MEMORY_GB
                                )
                            ),

                            source_details=(
                                oci.core.models
                                .InstanceSourceViaImageDetails(
                                    source_type="image",
                                    image_id=image,
                                    boot_volume_size_in_gbs=(
                                        BOOT_VOLUME_GB
                                    )
                                )
                            ),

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

                    print("A1 INSTANCE REQUEST ACCEPTED!")
                    print("VM OCID:", vm.id)

                    break

                except oci.exceptions.ServiceError as e:

                    if is_capacity_error(e):
                        print("Capacity unavailable:", e.message)
                        continue

                    if is_rate_limit_error(e):
                        print("Rate limited. Waiting 60 seconds...")
                        time.sleep(60)
                        continue

                    raise

            if vm is not None:
                break

            if round_number < MAX_PROVISION_ROUNDS:
                time.sleep(PROVISION_RETRY_SECONDS)

        if vm is None:
            print("No A1 capacity available.")
            return

    # ======================================
    # WAIT FOR VM
    # ======================================

    for attempt in range(MAX_VM_WAIT_ATTEMPTS):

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
            "VM did not reach RUNNING state."
        )

    # ======================================
    # ATTACH DATA VOLUME
    # ======================================

    if (
        existing_data_volume is not None
        and existing_data_volume.availability_domain != ad
    ):
        raise RuntimeError(
            "Data volume and VM are in different "
            "availability domains."
        )

    vol = attach_data_volume(
        compute,
        block,
        compartment,
        ad,
        vm.id,
        existing_data_volume
    )

    # ======================================
    # FINAL REPORT
    # ======================================

    print("\n========== PROVISIONING COMPLETE ==========")

    print("Instance OCID:", vm.id)
    print("Instance name:", INSTANCE_NAME)
    print("Shape:", SHAPE)
    print("OCPU:", OCPUS)
    print("RAM:", MEMORY_GB, "GB")
    print("Boot volume:", BOOT_VOLUME_GB, "GB")

    if vol:
        print("Data volume OCID:", vol.id)
        print("Data volume size:", vol.size_in_gbs, "GB")

    print("============================================")


# ==========================================
# MAIN
# ==========================================

def main():

    key_file = None

    try:

        private_key = get_env("OCI_PRIVATE_KEY")

        with tempfile.NamedTemporaryFile(
            mode="w",
            delete=False
        ) as f:

            f.write(private_key + "\n")
            key_file = f.name

        os.chmod(key_file, 0o600)

        config = {

            "user": get_env("OCI_USER"),

            "fingerprint": get_env("OCI_FINGERPRINT"),

            "tenancy": get_env("OCI_TENANCY"),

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

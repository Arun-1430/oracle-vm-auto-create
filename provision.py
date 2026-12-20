
import os
import time
import tempfile
import oci

# ==========================================
# MARKET DATA ENGINE - ORACLE ALWAYS FREE
# ==========================================

INSTANCE_NAME = "market-data-engine-a1"
VOLUME_NAME = "market-data-storage-150gb"

REGION = "ap-mumbai-1"
SHAPE = "VM.Standard.A1.Flex"

# A1 Always Free resource configuration
OCPUS = 2
MEMORY_GB = 12

# OCI minimum boot volume is 50 GB
BOOT_VOLUME_GB = 50

# Combined boot + data storage = 200 GB
DATA_VOLUME_GB = 150

RETRYABLE_CODES = (
    "OutOfHostCapacity",
    "InsufficientCapacity",
)

# ==========================================
# MAIN
# ==========================================

def main():

    key_file = None

    try:

        # ==================================
        # LOAD OCI PRIVATE KEY
        # ==================================

        with tempfile.NamedTemporaryFile(
            mode="w",
            delete=False
        ) as f:

            f.write(os.environ["OCI_PRIVATE_KEY"])
            key_file = f.name

        os.chmod(key_file, 0o600)

        # ==================================
        # OCI AUTHENTICATION
        # ==================================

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

        # ==================================
        # FIND AVAILABILITY DOMAIN
        # ==================================

        ads = identity.list_availability_domains(
            compartment_id=config["tenancy"]
        ).data

        if not ads:
            raise RuntimeError(
                "No availability domain found"
            )

        ad = ads[0].name

        print("Region:", REGION)
        print("Availability domain:", ad)

        # ==================================
        # CHECK EXISTING INSTANCE
        # ==================================

        instances = compute.list_instances(
            compartment_id=compartment,
            display_name=INSTANCE_NAME
        ).data

        vm = None

        for existing in instances:

            if existing.availability_domain == ad:

                vm = existing

                if existing.lifecycle_state == "TERMINATED":
                    raise RuntimeError(
                        "Existing instance is terminated. "
                        "Review it before provisioning again."
                    )

                print(
                    "Existing instance:",
                    existing.id,
                    existing.lifecycle_state
                )

                break

        # ==================================
        # CREATE VM IF NOT PRESENT
        # ==================================

        if vm is None:

            print("Requesting A1 Flex instance...")

            details = oci.core.models.LaunchInstanceDetails(

                availability_domain=ad,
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

                metadata={
                    "ssh_authorized_keys": ssh_key
                }
            )

            response = compute.launch_instance(details)

            vm = response.data

            print("VM creation submitted:", vm.id)

        # ==================================
        # WAIT FOR VM TO BECOME RUNNING
        # ==================================

        print("Waiting for VM to become RUNNING...")

        for attempt in range(30):

            vm = compute.get_instance(vm.id).data

            print("VM state:", vm.lifecycle_state)

            if vm.lifecycle_state == "RUNNING":
                break

            if vm.lifecycle_state in (
                "TERMINATED",
                "TERMINATING"
            ):
                raise RuntimeError(
                    "VM entered state: " + vm.lifecycle_state
                )

            time.sleep(20)

        else:

            print("VM is still provisioning.")
            print("Check Oracle Console before next action.")
            return

        # ==================================
        # CREATE DATA BLOCK VOLUME
        # ==================================

        volumes = block.list_volumes(
            compartment_id=compartment,
            availability_domain=ad
        ).data

        data_volume = next(
            (
                v for v in volumes
                if v.display_name == VOLUME_NAME
            ),
            None
        )

        if data_volume is None:

            print("Creating 150 GB data volume...")

            volume_details = oci.core.models.CreateVolumeDetails(

                availability_domain=ad,
                compartment_id=compartment,
                display_name=VOLUME_NAME,
                size_in_gbs=DATA_VOLUME_GB

            )

            volume_response = block.create_volume(
                volume_details
            )

            data_volume = volume_response.data

            print(
                "Volume creation submitted:",
                data_volume.id
            )

        # ==================================
        # WAIT FOR VOLUME AVAILABLE
        # ==================================

        print("Waiting for data volume...")

        for attempt in range(30):

            data_volume = block.get_volume(
                data_volume.id
            ).data

            print(
                "Volume state:",
                data_volume.lifecycle_state
            )

            if data_volume.lifecycle_state == "AVAILABLE":
                break

            if data_volume.lifecycle_state == "FAULTY":
                raise RuntimeError(
                    "Block volume is faulty"
                )

            time.sleep(20)

        else:

            print("Block volume is still provisioning.")
            return

        # ==================================
        # CHECK EXISTING ATTACHMENTS
        # ==================================

        attachments = compute.list_volume_attachments(
            compartment_id=compartment,
            availability_domain=ad,
            instance_id=vm.id
        ).data

        attached = any(
            a.volume_id == data_volume.id
            and a.lifecycle_state in (
                "ATTACHED",
                "ATTACHING"
            )
            for a in attachments
        )

        if not attached:

            print("Attaching data volume...")

            attachment_details = (
                oci.core.models.AttachVolumeDetails(
                    instance_id=vm.id,
                    volume_id=data_volume.id,
                    type="paravirtualized",
                    display_name=VOLUME_NAME
                )
            )

            attachment = compute.attach_volume(
                attachment_details
            ).data

            print(
                "Attachment submitted:",
                attachment.id
            )

        else:

            print("Data volume already attached.")

        # ==================================
        # FINAL STATUS
        # ==================================

        print("===================================")
        print("PROVISIONING REQUESTS COMPLETED")
        print("===================================")

        print("VM OCID:", vm.id)
        print("VM state:", vm.lifecycle_state)

        print("Data volume OCID:", data_volume.id)
        print("Data volume size:", data_volume.size_in_gbs, "GB")

        print("OCPUs:", OCPUS)
        print("RAM:", MEMORY_GB, "GB")

        print("Boot volume:", BOOT_VOLUME_GB, "GB")
        print("Data volume:", DATA_VOLUME_GB, "GB")

        print("Total storage:", BOOT_VOLUME_GB + DATA_VOLUME_GB, "GB")

        print("Next: Format and mount data volume.")

    # ==================================
    # OCI API ERROR HANDLING
    # ==================================

    except oci.exceptions.ServiceError as e:

        message = (e.message or "").lower()

        if (
            e.code in RETRYABLE_CODES
            or "out of host capacity" in message
        ):

            print("Oracle host capacity unavailable.")
            print("Retry during the next scheduled workflow.")

        else:

            print("OCI API error:", e.code)
            print("HTTP status:", e.status)
            print("Message:", e.message)

            raise

    finally:

        if key_file and os.path.exists(key_file):
            os.remove(key_file)


# ==========================================
# ENTRY POINT
# ==========================================

if __name__ == "__main__":
    main()

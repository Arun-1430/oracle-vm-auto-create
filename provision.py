
import os
import tempfile
import oci

INSTANCE_NAME = "market-data-engine-a1"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12
BOOT_VOLUME_GB = 50

def main():
    key_file = None

    try:
        # Read credentials from GitHub Secrets
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write(os.environ["OCI_PRIVATE_KEY"])
            key_file = f.name

        os.chmod(key_file, 0o600)

        config = {
            "user": os.environ["OCI_USER"],
            "fingerprint": os.environ["OCI_FINGERPRINT"],
            "tenancy": os.environ["OCI_TENANCY"],
            "region": "ap-mumbai-1",
            "key_file": key_file,
        }

        compartment = os.environ["OCI_COMPARTMENT"]
        subnet = os.environ["OCI_SUBNET"]
        image = os.environ["OCI_IMAGE"]
        ssh_key = os.environ["OCI_SSH_PUBLIC_KEY"]

        identity = oci.identity.IdentityClient(config)
        compute = oci.core.ComputeClient(config)

        # Discover availability domain
        ads = identity.list_availability_domains(
            compartment_id=config["tenancy"]
        ).data

        if not ads:
            raise RuntimeError("No availability domain found")

        ad = ads[0].name

        # Avoid duplicate instance creation
        instances = compute.list_instances(
            compartment_id=compartment,
            display_name=INSTANCE_NAME
        ).data

        if instances:
            print("An instance with this name already exists.")
            for vm in instances:
                print(vm.id, vm.lifecycle_state)
            return

        print("Attempting A1 Flex provisioning...")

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

        print("SUCCESS: Instance creation request submitted.")
        print("Instance OCID:", response.data.id)
        print("Lifecycle state:", response.data.lifecycle_state)

    except oci.exceptions.ServiceError as e:
    message = (e.message or "").lower()

    if (
        e.code in ("OutOfHostCapacity", "InsufficientCapacity")
        or "out of host capacity" in message
    ):
        print("Oracle A1 capacity unavailable.")
        print("Will retry during the next scheduled run.")
    else:
        print("Oracle API error:", e.code)
        print("Status:", e.status)
        raise

    finally:
        if key_file and os.path.exists(key_file):
            os.remove(key_file)


if __name__ == "__main__":
    main()

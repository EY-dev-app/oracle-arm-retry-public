import datetime as dt
import os
import sys
import time
import uuid

import oci

SHAPE = "VM.Standard.A1.Flex"
REGION = "eu-frankfurt-1"
NAME = "BTR-Server"
TAG = "btr-arm-retry"
NO_RETRY = oci.retry.NoneRetryStrategy()
CYCLES = 4
AD_DELAY_SECONDS = 15

def output(value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write("result=" + value + "\n")

def all_pages(method, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(method, *args, **kwargs).data

def main():
    end = dt.datetime.fromisoformat(os.environ["RETRY_UNTIL_UTC"].replace("Z", "+00:00"))
    if dt.datetime.now(dt.timezone.utc) >= end:
        output("expired")
        return
    profiles = [(2, 12), (2, 8), (2, 6)]
    indices = range(len(profiles))
    config = dict(user=os.environ["OCI_USER"], tenancy=os.environ["OCI_TENANCY"],
                  fingerprint=os.environ["OCI_FINGERPRINT"], region=REGION,
                  key_content=os.environ["OCI_API_PRIVATE_KEY"])
    oci.config.validate_config(config)
    compartment = config["tenancy"]
    pubkey = os.environ["SSH_PUBLIC_KEY"].strip()
    if not pubkey.startswith(("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-")) or "\n" in pubkey:
        raise ValueError("SSH_PUBLIC_KEY must be a single OpenSSH public key.")
    compute = oci.core.ComputeClient(config, retry_strategy=NO_RETRY, timeout=(10, 30))
    network = oci.core.VirtualNetworkClient(config, retry_strategy=NO_RETRY, timeout=(10, 30))
    identity = oci.identity.IdentityClient(config, retry_strategy=NO_RETRY, timeout=(10, 30))
    block = oci.core.BlockstorageClient(config, retry_strategy=NO_RETRY, timeout=(10, 30))
    subscriptions = identity.list_region_subscriptions(compartment).data
    if not any(r.region_name == REGION and r.is_home_region for r in subscriptions):
        raise RuntimeError("Frankfurt must be the home region.")
    compartments = [compartment] + [c.id for c in all_pages(identity.list_compartments, compartment, compartment_id_in_subtree=True, access_level="ANY") if c.lifecycle_state == "ACTIVE"]
    ads = sorted(a.name for a in identity.list_availability_domains(compartment).data)
    micro_exists = False
    for cid in compartments:
        for inst in all_pages(compute.list_instances, cid):
            if inst.lifecycle_state not in ("TERMINATED", "TERMINATING") and inst.shape == "VM.Standard.E2.1.Micro":
                micro_exists = True
            if inst.lifecycle_state not in ("TERMINATED", "TERMINATING") and (inst.shape == SHAPE or inst.display_name == NAME or (inst.freeform_tags or {}).get("purpose") == TAG):
                if inst.display_name == NAME or (inst.freeform_tags or {}).get("purpose") == TAG:
                    print("Existing target instance found; no duplicate will be created.")
                    output("success")
                    return
                raise RuntimeError("Another A1 instance exists; stopping to protect the free quota.")
    used = 0
    for cid in compartments:
        for vol in all_pages(block.list_volumes, compartment_id=cid):
            if vol.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                used += int(vol.size_in_gbs)
        for ad in ads:
            for vol in all_pages(block.list_boot_volumes, availability_domain=ad, compartment_id=cid):
                if vol.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                    used += int(vol.size_in_gbs)
    if used + 50 > 200:
        raise RuntimeError("Combined storage could exceed the 200 GB free quota.")
    vcns = [v for v in all_pages(network.list_vcns, compartment) if v.display_name == "BTR-Network" and v.lifecycle_state == "AVAILABLE"]
    if len(vcns) != 1:
        raise RuntimeError("Expected one existing BTR-Network.")
    subnets = [s for s in all_pages(network.list_subnets, compartment, vcn_id=vcns[0].id) if not s.prohibit_public_ip_on_vnic and s.availability_domain is None and s.lifecycle_state == "AVAILABLE"]
    if len(subnets) != 1:
        raise RuntimeError("Expected one regional public subnet.")
    # Account checks above run once per process; only the launch attempts repeat.
    dry_run = os.environ.get("DRY_RUN") == "true"
    cycles = 1 if dry_run else CYCLES
    deadline = float(os.environ.get("RUN_DEADLINE") or time.time() + 1500)
    image_cache = {}
    attempted = False
    for cycle in range(1, cycles + 1):
        if time.time() >= deadline:
            break
        print(f"Starting profile cycle {cycle} of {cycles}.", flush=True)
        for index in indices:
            micro = index == len(profiles)
            if micro and micro_exists:
                print("Micro already exists; skipping fallback.")
                continue
            if attempted and os.environ.get("DRY_RUN") != "true":
                print("Waiting 120 seconds before next ARM profile.", flush=True)
                time.sleep(120)
            if dt.datetime.now(dt.timezone.utc) >= end:
                output("expired")
                return
            attempted = True
            shape = "VM.Standard.E2.1.Micro" if micro else SHAPE
            cpu, ram = (0.125, 1) if micro else profiles[index]
            name = "BTR-Micro" if micro else NAME
            tag = "btr-micro-retry" if micro else TAG
            print(f"Profile: {shape}, {cpu} OCPU, {ram} GB RAM")
            if shape not in image_cache:
                image_cache[shape] = all_pages(compute.list_images, compartment, shape=shape, operating_system="Canonical Ubuntu")
            images = [i for i in image_cache[shape] if i.lifecycle_state == "AVAILABLE" and i.base_image_id is None and i.display_name.startswith("Canonical-Ubuntu-24.04") and (("aarch64" in i.display_name.lower()) != micro)]
            if not images:
                if micro:
                    print("No compatible Micro image; skipping fallback.")
                    continue
                raise RuntimeError("No matching Ubuntu 24.04 ARM platform image found.")
            image = max(images, key=lambda i: i.time_created)
            print("Compatible Ubuntu image selected.")
            if os.environ.get("DRY_RUN") == "true":
                print("Dry run passed: selected profile, 50 GB balanced boot volume, existing Frankfurt network.")
                continue
            ad_attempted = False
            for ad in ads:
                if micro and not any(s.shape == shape for s in all_pages(compute.list_shapes, compartment, availability_domain=ad, image_id=image.id)):
                    continue
                if ad_attempted:
                    print(f"Waiting {AD_DELAY_SECONDS} seconds before next AD.", flush=True)
                    time.sleep(AD_DELAY_SECONDS)
                if dt.datetime.now(dt.timezone.utc) >= end:
                    output("expired")
                    return
                ad_attempted = True
                details = oci.core.models.LaunchInstanceDetails(
                    availability_domain=ad, compartment_id=compartment,
                    display_name=name, shape=shape,
                    shape_config=None if micro else oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=cpu, memory_in_gbs=ram),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image.id, boot_volume_size_in_gbs=50, boot_volume_vpus_per_gb=10),
                    create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnets[0].id, assign_public_ip=True),
                    metadata={"ssh_authorized_keys": pubkey},
                    freeform_tags={"purpose": tag},
                    is_pv_encryption_in_transit_enabled=True)
                try:
                    response = compute.launch_instance(details, opc_retry_token=str(uuid.uuid4()), retry_strategy=NO_RETRY)
                    print("Instance creation accepted:", response.data.lifecycle_state)
                    output("retry" if micro else "success")
                    return
                except oci.exceptions.ServiceError as exc:
                    if exc.status == 429:
                        print("OCI rate limited; ending this run without further requests.")
                        output("rate_limited")
                        return
                    elif "out of host capacity" in exc.message.lower():
                        print("AD", ads.index(ad) + 1, ": out of host capacity")
                    else:
                        raise

    if os.environ.get("DRY_RUN") == "true":
        output("dry_run")
        return
    output("retry")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        if isinstance(exc, oci.exceptions.ServiceError) and exc.status == 429:
            print("OCI rate limited during preflight; ending this run.")
            output("rate_limited")
            sys.exit(0)
        if isinstance(exc, oci.exceptions.ServiceError) and exc.status >= 500:
            print("Transient OCI service error; HTTP status:", exc.status)
            output("transient")
            sys.exit(0)
        if isinstance(exc, oci.exceptions.RequestException):
            print("Transient OCI request error; retrying later.")
            output("transient")
            sys.exit(0)
        # Avoid dumping configuration or credentials into logs.
        if isinstance(exc, oci.exceptions.ServiceError):
            print("OCI request failed; HTTP status:", exc.status)
        else:
            print("Stopped:", type(exc).__name__)
        output("error")
        sys.exit(1)

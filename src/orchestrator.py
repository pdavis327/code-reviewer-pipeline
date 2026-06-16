"""Creates the ephemeral Kubernetes Job that runs an opencode review.

The Job spec is written to satisfy OpenShift's ``restricted-v2`` SCC: it does
not pin a UID, drops all capabilities, runs as non-root and forbids privilege
escalation. Config and secrets are injected via ``envFrom`` so the worker
inherits exactly what the listener was given.
"""
import logging

from kubernetes import client, config

logger = logging.getLogger(__name__)


class JobOrchestrator:
    def __init__(self):
        try:
            config.load_incluster_config()
            logger.info("Loaded in-cluster Kubernetes configuration.")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("Loaded local kube-config.")
        self.batch_v1 = client.BatchV1Api()

    def create_review_job(
        self,
        name: str,
        namespace: str,
        worker_image: str,
        config_map_name: str,
        secret_name: str,
        pr_env: dict[str, str],
        service_account: str = "code-reviewer",
    ) -> str:
        # Non-secret config + secrets are pulled in wholesale; per-PR values are
        # layered on top as explicit env vars.
        env_from = [
            client.V1EnvFromSource(config_map_ref=client.V1ConfigMapEnvSource(name=config_map_name)),
            client.V1EnvFromSource(secret_ref=client.V1SecretEnvSource(name=secret_name)),
        ]
        env = [client.V1EnvVar(name=k, value=str(v)) for k, v in pr_env.items()]

        container = client.V1Container(
            name="opencode-worker",
            image=worker_image,
            command=["python", "-m", "src.worker"],
            env=env,
            env_from=env_from,
            resources=client.V1ResourceRequirements(
                requests={"cpu": "250m", "memory": "512Mi"},
                limits={"cpu": "1", "memory": "2Gi"},
            ),
            security_context=client.V1SecurityContext(
                allow_privilege_escalation=False,
                run_as_non_root=True,
                capabilities=client.V1Capabilities(drop=["ALL"]),
                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
            ),
            volume_mounts=[
                client.V1VolumeMount(name="work", mount_path="/work"),
                client.V1VolumeMount(name="home", mount_path="/home/opencode"),
                client.V1VolumeMount(name="outputs", mount_path="/outputs"),
            ],
        )

        pod_spec = client.V1PodSpec(
            containers=[container],
            restart_policy="Never",
            service_account_name=service_account,
            security_context=client.V1PodSecurityContext(
                run_as_non_root=True,
                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
            ),
            volumes=[
                client.V1Volume(name="work", empty_dir=client.V1EmptyDirVolumeSource()),
                client.V1Volume(name="home", empty_dir=client.V1EmptyDirVolumeSource()),
                client.V1Volume(name="outputs", empty_dir=client.V1EmptyDirVolumeSource()),
            ],
        )

        template = client.V1PodTemplateSpec(
            metadata=client.V1ObjectMeta(labels={"app": "opencode-worker"}),
            spec=pod_spec,
        )

        job = client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(
                name=name,
                labels={"app": "opencode-worker", "app.kubernetes.io/managed-by": "code-reviewer"},
            ),
            spec=client.V1JobSpec(
                template=template,
                backoff_limit=1,
                # Auto-clean finished Jobs so the namespace doesn't fill up.
                ttl_seconds_after_finished=3600,
                active_deadline_seconds=1800,
            ),
        )

        self.batch_v1.create_namespaced_job(namespace=namespace, body=job)
        logger.info("Created review Job '%s' in namespace '%s'.", name, namespace)
        return name

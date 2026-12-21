# Tentris Helm chart

Runs [Tentris](https://tentris.io) on Kubernetes: one pod with one disk.

## Install

The chart is published to the OCI registry `oci://ghcr.io/tentris/charts/tentris`.

```sh
helm install tentris oci://ghcr.io/tentris/charts/tentris --namespace tentris --create-namespace
kubectl --namespace tentris port-forward svc/tentris 9080:9080
```

To check that the server is ready, the following command can be executed in another terminal.

```sh
curl --fail http://localhost:9080/health/ready
```

Once the server is ready, the UI can be accessed at http://localhost:9080/ui.

## Production install

Some settings only take effect on the first start and need to be configured before `helm install`:

1. Create the namespace with `kubectl create namespace tentris`.
2. If needed, create the StorageClass ([Storage](#storage)).
3. Create the Secrets ([Authentication](#authentication) and [License](#license)).
4. Write all settings into a values file, and pass it with `-f` on every install and upgrade.
   `helm show values oci://ghcr.io/tentris/charts/tentris` prints all settings with their defaults.
5. Install with a fixed chart version, so that an upgrade does not pull a newer chart by surprise:

   ```sh
   helm upgrade --install tentris oci://ghcr.io/tentris/charts/tentris --version <chart version> \
     --namespace tentris -f values.yaml
   ```

   `helm show chart oci://ghcr.io/tentris/charts/tentris` prints the latest chart version.

## Good to know

- The chart always runs one pod.
  A second pod would get its own empty disk.
- `helm uninstall` keeps the data.
  To delete it, delete the volume claim `data-tentris-0` (for a release named `tentris`).
- The pod runs as user 998. The user does not have root privileges.
  This works in namespaces with the `restricted` Pod Security Standard.
- Changing `config` (i.e., the config file) restarts the pod.
- Changing the content of the license or TLS Secret does not restart the pod.
  Restart the pod with `kubectl --namespace tentris rollout restart statefulset/tentris`.

## Configuration

Secrets must be in the same namespace as the release.
Create the namespace before the Secrets with `kubectl create namespace tentris`.

### Config file

`config` holds the text of a Tentris config file (TOML), for example [`examples/example-config.toml`](examples/example-config.toml).
The [configuration reference](https://docs.tentris.io/configuration_file.html) lists all keys and their default values.

```yaml
config: |
  [serve]
  log-output-format = "json"
  limit-query-duration-secs = 600
```

The config file can be passed with `--set-file` on `install` and `upgrade`:

```sh
helm upgrade --install tentris oci://ghcr.io/tentris/charts/tentris --namespace tentris --set-file config=tentris-config.toml
```

Notes:

- `datastore-path`, `debug-log-path` and `serve.bind-address` are ignored; the chart and image set their value.
- Tentris does not start if the config has an unknown key; in such a case, the config needs to be fixed and followed by `helm upgrade`.

### Example config

[`examples/example-config.toml`](examples/example-config.toml) turns on JSON logs, the union default graph and the endpoint for AI agents.
The chart does not read it.

### Authentication

Create a secret with the keys `username` and `password`, then name it in `auth.existingSecret`:

```sh
kubectl --namespace tentris create secret generic tentris-auth \
  --from-literal=username=admin --from-literal=password="${PASSWORD}"
```

```yaml
auth:
  existingSecret: tentris-auth
```

- If the secret does not have both keys, the pod does not start.
- The user is created only on the first start, when the datastore is empty.
- Changing the secret later does not change the password.
- Turning authentication on for an existing datastore leaves you with no user to log in as.
- Turn authentication on only with the secret; the configuration file should not be used.

### License

Without a license, Tentris runs under the non-commercial license.
Create a secret with the key `tentris-license.toml`, then name it in `license.existingSecret`:

```sh
kubectl --namespace tentris create secret generic tentris-license --from-file=tentris-license.toml
```

```yaml
license:
  existingSecret: tentris-license
```

If the secret does not have that key, the pod does not start.

### TLS

Handling TLS at the ingress is usually simpler.
For TLS in the pod itself, name a `kubernetes.io/tls` secret in `tls.existingSecret`:

```sh
kubectl --namespace tentris create secret tls tentris-tls --cert=tls.crt --key=tls.key
```

```yaml
tls:
  existingSecret: tentris-tls
```

### Storage

A block storage that supports `fsGroup` is required (e.g., the standard disks of AWS, Google Cloud, or Azure).
The pod runs without root and `fsGroup` lets the pod create its data folder on the volume.
File shares such as NFS do not work, because they ignore `fsGroup`.

Tentris keeps snapshots of its data.
On XFS or btrfs, a snapshot takes almost no space, whereas, on ext4, a snapshot is a full copy.
```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: tentris-sc
provisioner: ebs.csi.aws.com   # or pd.csi.storage.gke.io, disk.csi.azure.com, ...
parameters:
  csi.storage.k8s.io/fstype: xfs # use ext4, if xfs is not supported
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
reclaimPolicy: Retain
```

With `Retain`, deleting the PVC keeps the disk; the PersistentVolume and the disk need to be manually removed when the data is no longer needed.

```yaml
persistence:
  storageClassName: tentris-sc
  size: 100Gi
```

To grow the disk after the install, the size of the volume claim `data-tentris-0` (for a release named `tentris`) needs to be edited.
Using `helm upgrade` does not work, because Kubernetes does not allow changes to a StatefulSet's volume claim template.

### Resources

The chart sets no resources by default.
For example, the suggested resources for an instance of the Berlin SPARQL Benchmark (BSBM) with 100M triples are 32 GB of memory and a 150 GB disk (gp3 on AWS, or similar):

```yaml
resources:
  requests:
    memory: 32Gi
  limits:
    memory: 32Gi
persistence:
  storageClassName: tentris-sc
  size: 150Gi
```

The number of cores (``resources.requests.cpu``) to be used needs to be adjusted according to the required number of concurrent reads (i.e., one CPU per read operation).

### Ingress

Many ingress controllers stop a request after 60 seconds and limit the size of request bodies.
Their limits need to be raised to match the limits set in the config of Tentris.
If Tentris serves HTTPS itself (`tls.existingSecret`), the ingress also needs to connect to it over HTTPS.

### Read-only replicas

`replication.enabled: true` runs read-only replicas next to the primary, in the StatefulSet `<fullname>-ro`:

```yaml
auth:
  existingSecret: tentris-auth
replication:
  enabled: true
  replicas: 2
networkPolicy:
  enabled: true
```

- Writes go to the Service `<fullname>`, the primary. Reads can go to the Service `<fullname>-ro`, the replicas.
  A replica refuses writes with 403 and answers with the headers `X-Tentris-Role`, `X-Tentris-Pod` and
  `X-Tentris-Lag`, the seconds its data is behind the primary.
- The sidecars run `tentris-replica` from `replication.image`: `source` next to the primary, `follow` and `proxy` in
  each replica.
- `source` streams the primary's transaction log, with a mark at least every second that tells up to which byte the
  log was complete at which time. On its first start, a replica copies the primary's latest snapshot and log, and its
  Tentris rebuilds its datastore from them, within `replication.repairTimeoutSeconds`. Then the replica applies the
  new log entries once every `replication.intervalSeconds`, the inserts of an interval merged into updates of at most
  `replication.mergeBytes`. Each update also stores the log position, so a restarted replica continues where it
  stopped.
- A replica gets reads only while its data is at most `replication.maxLagSeconds` behind the primary, measured by
  the newest mark that it has applied.
- Replication needs `auth.existingSecret`, and does not work with TLS inside the pod.
- The primary keeps its whole transaction log while replication is on, so the log grows with every write, and a
  new replica replays it from the primary's last snapshot. Size the volumes for that.
- A new replica's Tentris replays each log entry written since the latest snapshot, one update at a time.
  Load a large dataset with `tentris load` while the primary is stopped, before replicas are added: the load ends
  with a snapshot, so a new replica starts with almost nothing to replay.
- Replicas replay SPARQL updates. A Graph Store Protocol write on the primary stops each replica until its pod
  restarts and copies the primary again. A `LOAD` makes each replica download the URL itself, which
  `networkPolicy.enabled` does not allow. Inserts with blank nodes are applied one update at a time.
- With `networkPolicy.enabled`, only the replicas reach the primary's replication port, and the replicas reach
  only the primary and DNS.

## Loading data

Tentris reads N-Triples, Turtle, N-Quads, TriG, RDF/XML and JSON-LD.

Send files over HTTP, through a port-forward or the ingress.
Leave out `--user` if authentication is off.

```sh
kubectl --namespace tentris port-forward svc/tentris 9080:9080 &

# Replace the default graph with a file.
curl --fail-with-body --user "admin:${PASSWORD}" --request PUT \
  --header 'Content-Type: text/turtle' --upload-file data.ttl \
  'http://localhost:9080/graph-store?default'

# Replace a named graph with a file.
curl --fail-with-body --user "admin:${PASSWORD}" --request PUT \
  --header 'Content-Type: application/n-triples' --upload-file dump.nt \
  --url-query 'graph=http://example.org/dump' 'http://localhost:9080/graph-store'

# Add a file with named graphs (N-Quads or TriG) to the dataset.
curl --fail-with-body --user "admin:${PASSWORD}" --request POST \
  --header 'Content-Type: application/n-quads' --upload-file dump.nq \
  'http://localhost:9080/graph-store?dataset'

# Let Tentris download a file itself. The pod must be able to reach the URL.
curl --fail-with-body --user "admin:${PASSWORD}" \
  --data-urlencode 'update=LOAD <https://example.org/dump.nt> INTO GRAPH <http://example.org/dump>' \
  'http://localhost:9080/update'
```
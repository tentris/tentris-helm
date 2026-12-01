# Tentris Helm chart

Runs [Tentris](https://tentris.io) on Kubernetes: one pod with one disk.

## Install

```sh
helm install tentris ./deploy/helm --namespace tentris --create-namespace
kubectl --namespace tentris port-forward svc/tentris 9080:9080
```

Then open http://localhost:9080/ui.

To check that the server answers queries:

```sh
helm test tentris --namespace tentris
```

## Production install

Some settings only take effect on the first start and need to set them up before `helm install`:

1. Create the namespace with `kubectl create namespace tentris`.
2. If needed, create the StorageClass ([Storage](#storage)).
3. Create the Secrets ([Authentication](#authentication) and [License](#license)).
4. Write all settings into a values file, and pass it with `-f` on every install and upgrade.
5. Run `helm upgrade --install` with `--namespace tentris -f <file>`.
6. Run `helm test`.

## Good to know

- The chart always runs one pod.
  A second pod would get its own empty disk.
- `helm uninstall` keeps the data.
  To delete it, delete the volume claim `data-tentris-0` (for a release named `tentris`).
- `helm uninstall` leaves the test pod `tentris-test` behind.
  Delete it by hand if you ran `helm test`.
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
helm upgrade --install tentris ./deploy/helm --namespace tentris --set-file config=./deploy/helm/examples/example-config.toml
```

Notes:

- `datastore-path`, `debug-log-path` and `serve.bind-address` are ignored, the chart and image set them.
- Tentris does not start if the config has an unknown key, and the log names the key.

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

- The user is created only on the first start, when the datastore is empty.
- Changing the secret later does not change the password.
- Turning authentication on for an existing datastore leaves you with no user to log in as.
- Turn authentication on with the secret, not with `[serve.auth]` in `config`.
  Without the secret, no user is created that can log in.
  Use `[serve.auth]` in `config` only for its options, such as `allow-guests = true`.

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

Use block storage that supports `fsGroup`, such as the standard disks of AWS, Google Cloud, or Azure.
The pod runs without root and `fsGroup` lets the pod create its data folder on the volume.
File shares such as NFS do not work, because they ignore `fsGroup`.
`fsGroup` is required, because Tentris needs a folder that only its own user can access.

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

Tentris reads its data through memory, and that memory counts towards the pod's memory limit.
Set the limit high enough for the data that queries use often, or Tentris keeps reading it from disk.

### Ingress

Queries can run for minutes and uploads can be large, so raise the ingress limits.
With ingress-nginx, for example:

```yaml
ingress:
  enabled: true
  className: nginx
  annotations:
    nginx.ingress.kubernetes.io/proxy-read-timeout: "600"
    nginx.ingress.kubernetes.io/proxy-send-timeout: "600"
    nginx.ingress.kubernetes.io/proxy-body-size: "0"
  hosts:
    - host: tentris.example.org
      paths:
        - path: /
          pathType: Prefix
```

With TLS in the pod, also set `nginx.ingress.kubernetes.io/backend-protocol: HTTPS`.

## Loading data

Tentris reads N-Triples, Turtle, N-Quads, TriG and RDF/XML.

### Small datasets: while the server runs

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

# Let Tentris download a file itself. The pod must be able to reach the URL.
curl --fail-with-body --user "admin:${PASSWORD}" \
  --data-urlencode 'update=LOAD <https://example.org/dump.nt> INTO GRAPH <http://example.org/dump>' \
  'http://localhost:9080/update'
```

### Large datasets: before the server starts

Offline bulk-loading is faster for large datasets.
To use offline bulk-loading on the first start, set the environment variable `TENTRIS_RDF_FILE` to files or folders inside the pod.

```yaml
extraEnv:
  - name: TENTRIS_RDF_FILE
    value: /seed
extraVolumes:
  - name: seed
    persistentVolumeClaim:
      claimName: tentris-seed
extraVolumeMounts:
  - name: seed
    mountPath: /seed
    readOnly: true
startupProbe:
  periodSeconds: 10
  failureThreshold: 720 # 720 checks, 10 seconds apart, allow 2 hours.
```

- User 998 must be able to read the files.
- Any kind of volume works, for example an init container that downloads the files into an `emptyDir`.
- If you use `helm install --wait`, also set a `--timeout` longer than the expected loading time.
- If the pod stops during the load, the next start resumes it.
- After the first start, `TENTRIS_RDF_FILE` is not considered.

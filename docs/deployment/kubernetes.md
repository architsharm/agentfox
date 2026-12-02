# Run AgentFox on Kubernetes

This guide deploys the gateway and dashboard with plain Kubernetes manifests, without Helm. It was tested on a local kind v0.30.0 cluster running Kubernetes v1.34.0.

It assumes:

- `kubectl` is configured for the cluster.
- A PostgreSQL database is reachable from the cluster. Postgres is yours to bring: use a managed instance for real deployments, or the test `StatefulSet` below for a local cluster.
- The cluster has a default `StorageClass` for the evidence volume (and the test Postgres volume, if you use it). kind does; if yours does not, set `storageClassName` on the volume claims.
- The nodes can pull `ghcr.io/architsharm/agentfox/gateway:latest` and `ghcr.io/architsharm/agentfox/dashboard:latest`. Pin a release tag or digest rather than `latest` for production.

## Secrets

Generate two independent random values:

```bash
openssl rand -hex 32
openssl rand -hex 32
```

`AGENTFOX_SERVICE_AUTH_SECRET` authenticates the dashboard's sign-in call to the gateway, and the same value must be given to both. `AGENTFOX_AUDIT_SIGNING_KEY` makes the audit chain tamper-evident; keep a copy outside the cluster and outside the database. Rotating it is not the same as generating a new one: follow [key rotation](key-rotation.md).

The operator token (`nom_api_…`) is not an input to the gateway. It is minted after the first owner is created, and the CLI uses it as `AGENTFOX_API_KEY`. The Secret below carries an empty `AGENTFOX_API_KEY` key so you can store that token for later in-cluster jobs if you want to; neither deployment mounts it. You may delete that key if nothing in the cluster needs it.

## The manifests

Save this as `agentfox.yaml`, replace the database URL and the two random-value placeholders, then apply it:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: agentfox
---
apiVersion: v1
kind: Secret
metadata:
  name: agentfox-secrets
  namespace: agentfox
type: Opaque
stringData:
  # Example: postgresql+psycopg://agentfox:password@postgres.example.internal:5432/agentfox
  AGENTFOX_DATABASE_URL: postgresql+psycopg://agentfox:CHANGE_ME@postgres.example.internal:5432/agentfox
  AGENTFOX_SERVICE_AUTH_SECRET: CHANGE_ME_RANDOM_HEX_1
  AGENTFOX_AUDIT_SIGNING_KEY: CHANGE_ME_RANDOM_HEX_2
  # Leave empty until `agentfox admin users create ... --token` prints the first
  # operator token. Neither deployment reads this key.
  AGENTFOX_API_KEY: ""
  # Optional sign-in providers. Empty values disable those buttons; token sign-in
  # works without them.
  GITHUB_CLIENT_ID: ""
  GITHUB_CLIENT_SECRET: ""
  GOOGLE_CLIENT_ID: ""
  GOOGLE_CLIENT_SECRET: ""
  MICROSOFT_CLIENT_ID: ""
  MICROSOFT_CLIENT_SECRET: ""
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: agentfox-evidence
  namespace: agentfox
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Gi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agentfox-gateway
  namespace: agentfox
  labels:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: gateway
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app.kubernetes.io/name: agentfox
      app.kubernetes.io/component: gateway
  template:
    metadata:
      labels:
        app.kubernetes.io/name: agentfox
        app.kubernetes.io/component: gateway
    spec:
      securityContext:
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
      containers:
        - name: gateway
          image: ghcr.io/architsharm/agentfox/gateway:latest
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: AGENTFOX_DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: AGENTFOX_DATABASE_URL
            - name: AGENTFOX_ORG_ID
              value: org_default
            - name: AGENTFOX_ENVIRONMENT
              value: production
            - name: AGENTFOX_ALLOW_EGRESS
              value: "false"
            - name: AGENTFOX_DEFAULT_PROVIDER
              value: echo
            - name: AGENTFOX_DEFAULT_POLICY_MODE
              value: observe
            - name: AGENTFOX_FAIL_MODE
              value: open
            - name: AGENTFOX_ENFORCEMENT_BUDGET_MS
              value: "100"
            - name: AGENTFOX_DETECTOR_TIMEOUT_MS
              value: "40"
            - name: AGENTFOX_POLICY_ENGINE
              value: native
            - name: AGENTFOX_OPA_URL
              value: http://agentfox-opa:8181
            - name: AGENTFOX_ENABLED_DETECTORS
              value: >-
                ["injection.heuristic","pii.native","secrets.native","safety.lexicon",
                "schema.json","injection.classifier","injection.similarity"]
            - name: AGENTFOX_ACCEPT_RESTRICTED_MODEL_LICENSES
              value: "0"
            - name: AGENTFOX_AUDIT_SIGNING_KEY
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: AGENTFOX_AUDIT_SIGNING_KEY
            - name: AGENTFOX_SERVICE_AUTH_SECRET
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: AGENTFOX_SERVICE_AUTH_SECRET
            - name: AGENTFOX_EVIDENCE_DIR
              value: /var/agentfox/evidence
            # The browser origin of the dashboard. With the port-forward commands
            # below this is localhost; with an ingress use its https origin instead.
            - name: AGENTFOX_PLAYGROUND_CORS_ORIGIN
              value: http://localhost:3000
          readinessProbe:
            httpGet:
              path: /api/health
              port: http
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 10
          livenessProbe:
            httpGet:
              path: /api/health
              port: http
            initialDelaySeconds: 30
            periodSeconds: 30
            timeoutSeconds: 5
          volumeMounts:
            - name: evidence
              mountPath: /var/agentfox/evidence
      volumes:
        - name: evidence
          persistentVolumeClaim:
            claimName: agentfox-evidence
---
apiVersion: v1
kind: Service
metadata:
  name: agentfox-gateway
  namespace: agentfox
  labels:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: gateway
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: gateway
  ports:
    - name: http
      port: 8080
      targetPort: http
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agentfox-dashboard
  namespace: agentfox
  labels:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: dashboard
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: agentfox
      app.kubernetes.io/component: dashboard
  template:
    metadata:
      labels:
        app.kubernetes.io/name: agentfox
        app.kubernetes.io/component: dashboard
    spec:
      securityContext:
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
      containers:
        - name: dashboard
          image: ghcr.io/architsharm/agentfox/dashboard:latest
          ports:
            - name: http
              containerPort: 3000
          env:
            # Next's standalone server binds to $HOSTNAME; Kubernetes sets that to
            # the pod name, so listen on every interface explicitly.
            - name: HOSTNAME
              value: 0.0.0.0
            - name: AGENTFOX_API_URL
              value: http://agentfox-gateway:8080
            - name: GITHUB_CLIENT_ID
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: GITHUB_CLIENT_ID
                  optional: true
            - name: GITHUB_CLIENT_SECRET
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: GITHUB_CLIENT_SECRET
                  optional: true
            - name: GOOGLE_CLIENT_ID
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: GOOGLE_CLIENT_ID
                  optional: true
            - name: GOOGLE_CLIENT_SECRET
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: GOOGLE_CLIENT_SECRET
                  optional: true
            - name: MICROSOFT_CLIENT_ID
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: MICROSOFT_CLIENT_ID
                  optional: true
            - name: MICROSOFT_CLIENT_SECRET
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: MICROSOFT_CLIENT_SECRET
                  optional: true
            - name: AGENTFOX_SERVICE_AUTH_SECRET
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: AGENTFOX_SERVICE_AUTH_SECRET
            # The gateway address a visitor's browser can reach. With the
            # port-forward commands below this is localhost; with an ingress use
            # the gateway's public https origin instead.
            - name: AGENTFOX_PLAYGROUND_API_URL
              value: http://localhost:8080
          readinessProbe:
            httpGet:
              path: /login
              port: http
            periodSeconds: 10
            timeoutSeconds: 5
          livenessProbe:
            httpGet:
              path: /login
              port: http
            initialDelaySeconds: 30
            periodSeconds: 30
            timeoutSeconds: 5
---
apiVersion: v1
kind: Service
metadata:
  name: agentfox-dashboard
  namespace: agentfox
  labels:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: dashboard
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: dashboard
  ports:
    - name: http
      port: 3000
      targetPort: http
```

Apply it and wait for both deployments:

```bash
kubectl apply -f agentfox.yaml
kubectl -n agentfox rollout status deployment/agentfox-gateway
kubectl -n agentfox rollout status deployment/agentfox-dashboard
```

The gateway image is large because it carries the detector model weights; the first pull can take several minutes. If the dashboard image ever becomes ready while the gateway is still pulling, that is pull time rather than an application failure.

## Postgres for a test cluster

Use a managed PostgreSQL instance outside the cluster for real deployments. For a kind or minikube test cluster only, this manifest runs the same `postgres:16-alpine` image as the Compose file:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: agentfox
---
apiVersion: v1
kind: Service
metadata:
  name: agentfox-postgres
  namespace: agentfox
spec:
  clusterIP: None
  selector:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: postgres
  ports:
    - name: postgres
      port: 5432
      targetPort: postgres
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: agentfox-postgres
  namespace: agentfox
spec:
  serviceName: agentfox-postgres
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: agentfox
      app.kubernetes.io/component: postgres
  template:
    metadata:
      labels:
        app.kubernetes.io/name: agentfox
        app.kubernetes.io/component: postgres
    spec:
      containers:
        - name: postgres
          image: postgres:16-alpine
          ports:
            - name: postgres
              containerPort: 5432
          env:
            - name: POSTGRES_USER
              value: agentfox
            - name: POSTGRES_PASSWORD
              value: agentfox
            - name: POSTGRES_DB
              value: agentfox
          readinessProbe:
            exec:
              command: ["pg_isready", "-U", "agentfox"]
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 20
          volumeMounts:
            - name: data
              mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: ["ReadWriteOnce"]
        resources:
          requests:
            storage: 5Gi
```

Apply it before the main manifest and use this `AGENTFOX_DATABASE_URL` in the Secret:

```text
postgresql+psycopg://agentfox:agentfox@agentfox-postgres:5432/agentfox
```

The password is the Compose default so the test copy matches it. Change it, and use a Kubernetes Secret for `POSTGRES_PASSWORD`, outside a disposable test cluster.

## Check that it is up

Forward the gateway and dashboard in two terminals:

```bash
kubectl -n agentfox port-forward service/agentfox-gateway 8080:8080
kubectl -n agentfox port-forward service/agentfox-dashboard 3000:3000
```

The gateway's readiness probe and a load balancer's health check use `GET /api/health`:

```bash
curl --fail http://localhost:8080/api/health
curl --fail http://localhost:3000/login >/dev/null
```

A new database has no policy packs and no operators. Load the built-ins and create the first owner, whose token is printed once:

```bash
kubectl -n agentfox exec deployment/agentfox-gateway -- agentfox init --path /tmp
kubectl -n agentfox exec deployment/agentfox-gateway -- \
  agentfox admin users create you@example.com --role owner --token
```

Save the printed token as `AGENTFOX_API_KEY` in your shell. To keep it available to in-cluster jobs too, patch the Secret; do not mount it into the gateway or dashboard:

```bash
kubectl -n agentfox patch secret agentfox-secrets --type merge \
  -p "{\"stringData\":{\"AGENTFOX_API_KEY\":\"$AGENTFOX_API_KEY\"}}"
```

Open `http://localhost:3000/login`, choose **Self-hosted? Sign in with an API token** and paste the token. From a repository whose agents you want to register, run:

```bash
export AGENTFOX_API_KEY=nom_api_…
agentfox init --server http://localhost:8080
```

`init` reads the repository without running it and reports the agents and tools it found. Keep it running while the dashboard's attack test uses it. The dashboard asks you to add the agents it reported; choose **Add … to AgentFox**, after which they appear on the Agents page. Use `https://<your-gateway-host>` instead of the localhost forward when the gateway is behind an ingress.

ClusterIP services are deliberately not public. Put the gateway and dashboard behind an ingress that terminates TLS before real use, and make the two browser-facing values in the manifest the public origins: `AGENTFOX_PLAYGROUND_CORS_ORIGIN` is the dashboard origin, and `AGENTFOX_PLAYGROUND_API_URL` is the gateway origin.

## The optional OPA service

You do not need OPA for the manifest above: `AGENTFOX_POLICY_ENGINE` is `native`, so `AGENTFOX_OPA_URL` is unused. Run OPA only when you deliberately set `AGENTFOX_POLICY_ENGINE` to `opa`. The gateway falls back to the native evaluator if OPA is unreachable, because a policy-engine outage must not take the governed agent down.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agentfox-opa
  namespace: agentfox
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: agentfox
      app.kubernetes.io/component: opa
  template:
    metadata:
      labels:
        app.kubernetes.io/name: agentfox
        app.kubernetes.io/component: opa
    spec:
      containers:
        - name: opa
          image: openpolicyagent/opa:0.70.0
          args: ["run", "--server", "--addr=0.0.0.0:8181", "--log-level=error"]
          ports:
            - name: opa
              containerPort: 8181
---
apiVersion: v1
kind: Service
metadata:
  name: agentfox-opa
  namespace: agentfox
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: agentfox
    app.kubernetes.io/component: opa
  ports:
    - name: opa
      port: 8181
      targetPort: opa
```

Keep OPA as a ClusterIP service with no ingress or load balancer: its REST API has no authentication, so publishing it would let anyone on the network replace the policies.

## Upgrade

Back up the database first. Pin the new image tag or digest, stop the gateway, run the migration with the new image, then start the gateway again. Reusing the Secret keeps the migration pointed at the same database:

```bash
kubectl -n agentfox scale deployment/agentfox-gateway --replicas=0
kubectl -n agentfox set image deployment/agentfox-gateway \
  gateway=ghcr.io/architsharm/agentfox/gateway:<new-version>
kubectl -n agentfox delete job agentfox-db-upgrade --ignore-not-found
cat <<EOF | kubectl apply -f -
apiVersion: batch/v1
kind: Job
metadata:
  name: agentfox-db-upgrade
  namespace: agentfox
spec:
  backoffLimit: 1
  template:
    spec:
      restartPolicy: Never
      securityContext:
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
      containers:
        - name: migrate
          image: ghcr.io/architsharm/agentfox/gateway:<new-version>
          command: ["agentfox", "admin", "db", "upgrade"]
          env:
            - name: AGENTFOX_DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: agentfox-secrets
                  key: AGENTFOX_DATABASE_URL
EOF
kubectl -n agentfox wait --for=condition=complete job/agentfox-db-upgrade --timeout=5m
kubectl -n agentfox scale deployment/agentfox-gateway --replicas=1
kubectl -n agentfox rollout status deployment/agentfox-gateway
kubectl -n agentfox delete job agentfox-db-upgrade
```

Upgrade the dashboard after the gateway is healthy:

```bash
kubectl -n agentfox set image deployment/agentfox-dashboard \
  dashboard=ghcr.io/architsharm/agentfox/dashboard:<new-version>
kubectl -n agentfox rollout status deployment/agentfox-dashboard
```

If the migration job fails, leave the gateway scaled to zero and read the job logs before starting it again:

```bash
kubectl -n agentfox logs job/agentfox-db-upgrade
```

# Deploy Tomato Live with a Vercel public URL

The public URL is a **Vercel reverse proxy**. A separate, always-on Docker service runs FastAPI, the dispatch worker and SQLite together. This setup requires a persistent disk and may incur hosting costs. Deploying only the Python code to a short-lived function would lose local state and leave the queue without a reliable worker.

## 1. Build and test locally

Extract the ZIP, open the tomato-live folder and use Python 3.12 on Linux, macOS or WSL.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v
sh benchmark.sh
sh local.sh
```

Open http://127.0.0.1:8000/docs. In another activated terminal run `python smoke.py --expire` on a fresh database. Stop the server with Ctrl+C. The benchmark creates its own temporary database and listens on 8091. For repeat manual runs choose a new file with `DB_PATH=demo2.db sh local.sh`.

To build the same container used in deployment, run these commands with Docker installed. The generated JWT signing secret should stay stable across restarts.

```sh
docker build -t tomato-live .
export JWT_SECRET="$(openssl rand -hex 32)"
docker run --rm --name tomato -p 8000:8000 --env-file .env.example \
  -e JWT_SECRET -v tomato-data:/var/data tomato-live
```

## 2. Create the public GitHub repository

Create a **new** public repository after the brief unlocks. The extracted ZIP has no Git history. Run these commands from its top-level source folder with Git and GitHub CLI installed. Review the staged list for secrets before committing.

```sh
git init -b main
git add .
git diff --cached --name-only
git commit -m "Build Tomato Live dispatch and tracking API"
gh auth login
gh repo create tomato-live --public --source=. --remote=origin --push
```

If the name is taken, choose another unique name. Check the Actions tab for integration, benchmark and container smoke results.

## 3. Deploy the origin on Render

1. In the Render dashboard choose **New → Web Service** and connect the repository on main. Select **Docker**, repository root, Dockerfile at `./Dockerfile`, one always-on paid instance, and a region close to your users. Keep the image's default command.
2. Attach a persistent disk at **/var/data** before starting the service. Start with at least 1 GB for an evaluation. Monitor disk growth and back up with SQLite's online backup API. Keep one instance and one Uvicorn worker.
3. Set health check path **/health**. Let Render supply PORT. Configure the variables below in the service settings. Generate the signing secret locally with `openssl rand -hex 32` and paste its output as the value. Never commit that output.
4. Deploy. Copy the service HTTPS URL without a trailing slash. Verify `curl -fsS https://YOUR-SERVICE.onrender.com/health` returns `{"ok":true}`. Confirm the disk is attached before creating data.

| Variable | Evaluation value |
|---|---|
| JWT_SECRET | Unique random hex string from step 3 |
| WEBHOOK_SECRET | whsec_aiopen_r2_test |
| ENABLE_EVAL | 1 |
| DB_PATH | /var/data/tomato.db |
| RADIUS_METERS | 5000 |

The published test secret allows anyone to sign mock payments. Use an isolated demo service with synthetic data. For real use disable the actor factory with ENABLE_EVAL=0, replace the webhook secret and rotate JWT_SECRET to invalidate all demo tokens. Do not expose a real payment system through this mock pricing flow.

## 4. Deploy the gateway on Vercel

1. Replace **all four** occurrences of `https://tomato-origin.example.com` in `gateway/vercel.json` with the HTTPS origin from step 3. Preserve the destination paths. Use a literal URL. Do not put credentials in this file or point it at the Vercel URL.
2. Commit and push the file.

```sh
git add gateway/vercel.json
git commit -m "Connect Vercel gateway to the API origin"
git push
```

3. In Vercel choose **Add New → Project**, import the repository, select **Other** for framework and set **Root Directory** to **gateway**. Use no build command, no install command and serve the root of that directory as static files. Deploy to production. The gateway needs no secrets.
4. Use the production URL. Confirm anonymous requests can reach /health and /docs without Vercel login. The API enforces its own JWT checks. Leave caching off for API paths. The separate origin is also publicly reachable.

## 5. Verify before submission

Use a clean demo database and the activated local Python environment. Run smoke once before starting the evaluator. Other online riders near the same coordinates may receive offers, so wait at least 60 seconds between separate runs.

```sh
BASE=https://YOUR-PROJECT.vercel.app
curl -fsS "$BASE/health"
curl -fsS "$BASE/openapi.json" | python -m json.tool > /dev/null
python smoke.py --url "$BASE" --expire
```

Open **/docs** through the same URL. Check live streaming with smoke.py. If the first SSE message stalls, compare a fresh run directly against the origin and check proxy buffering. The stream sends a heartbeat every 15 seconds. If you see 404 on /health check the Vercel root and placeholder replacement. A 404 on /api/eval/actors alone usually means ENABLE_EVAL is unset. For 401 on payments check the secret, original bytes and server clock. For lost data verify the disk and DB_PATH.

Submit the public GitHub URL and the production Vercel base URL without /api. Keep the evaluation service up throughout testing.

### Hosting references

- [Vercel external rewrites](https://vercel.com/docs/routing/rewrites)
- [Vercel proxy timeouts](https://vercel.com/changelog/cdn-origin-timeout-increased-to-two-minutes)
- [Render Docker web services](https://render.com/docs/web-services)
- [Render persistent disks](https://render.com/docs/disks)

#!/usr/bin/env bash
# Run the load test at 10, 50, 100 and 200 users and keep the CSVs.
#
#   ./loadtest/run_matrix.sh http://localhost:5000 compose-cache
#   ./loadtest/run_matrix.sh http://<web-external-ip> gke-cache
#
# Results go to loadtest/results/<LABEL>_<users>_stats.csv (and friends).
# Each step takes 90 seconds plus a short pause, so about 7 minutes total.
# Then run:  python3 loadtest/summarize.py
set -euo pipefail

HOST=${1:?usage: run_matrix.sh HOST LABEL}
LABEL=${2:?usage: run_matrix.sh HOST LABEL}

cd "$(dirname "$0")/.."
mkdir -p loadtest/results

for users in 10 50 100 200; do
  echo "==> $LABEL: $users users for 90s"
  # --reset-stats throws away the numbers from the ramp-up, so each step
  # measures the system once all users are running
  locust -f loadtest/locustfile.py --headless \
    --host "$HOST" \
    -u "$users" -r 10 -t 90s \
    --reset-stats \
    --csv "loadtest/results/${LABEL}_${users}" \
    --only-summary \
    || echo "(some requests failed at $users users, going on to the next step)"
  # locust exits with 1 when any request failed; without the || above,
  # set -e would end the whole run there and skip the bigger steps
  # let queues drain before the next step
  sleep 10
done

echo "Done. Summarize with:  python3 loadtest/summarize.py"

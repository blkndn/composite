# pilot

Temporary. The throwaway pull requests that try this repository's merge queue add one file each under this folder, and the `pilot-…` jobs of `.github/workflows/ci.yml` read them. Nothing here is used by a library or by a consumer, and the folder goes away with the pilot.

| A pull request that adds or changes… | Makes its run… |
|---|---|
| a second file in a folder `collide/<name>/` | fail, on the pull request and in the queue: two pull requests that add one file each to the same folder pass alone and fail together |
| `hold/<name>`, holding a number of minutes from 0 to 150 | stay that long in the queue before it reports |
| `confirm/<name>` | wait in the queue for the approval of the environment `pilot-confirmation` |
| `confirm-without-record/<name>` | wait for the same approval without a deployment record |
| `fail/<name>` | fail in the queue, and pass on the pull request |

The environment `pilot-confirmation` must exist, with its required reviewer, before a pull request adds a `confirm` or `confirm-without-record` file or `pilot-tools.yml` runs `deploy`: GitHub creates an environment that a job names and does not find, without any protection, and the job would pass at once.

`hold`, `confirm`, `confirm-without-record` and `fail` count only in the queue and only for the entry that changes the file: once the file is on `main`, later entries ignore it. `opened/` receives the files that `.github/workflows/pilot-tools.yml` adds when it opens a pull request.

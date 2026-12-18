# Run Exposure stage 4

Build and start the service from this directory:

```sh
docker build -t exposure-stage-4 . && docker run -p 8080:8080 -e PORT=8080 -v exposure-stage-4-data:/data exposure-stage-4
```

The service listens on `0.0.0.0`; its default port is `8080`. State is stored under `/data`.

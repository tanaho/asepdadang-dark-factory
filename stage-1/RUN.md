# Run Exposure stage 1

Build and start the service from this directory:

```sh
docker build -t exposure-stage-1 . && docker run -p 8080:8080 -e PORT=8080 -v exposure-stage-1-data:/data exposure-stage-1
```

The service listens on `0.0.0.0`; its default port is `8080`. State is stored under `/data`.

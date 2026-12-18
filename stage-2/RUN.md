# Run Exposure stage 2

Build and start the service from this directory:

```sh
docker build -t exposure-stage-2 . && docker run -p 8080:8080 -e PORT=8080 -v exposure-stage-2-data:/data exposure-stage-2
```

The service listens on `0.0.0.0`; its default port is `8080`. State is stored under `/data`.

---
title: API Reference
sidebar_label: API Reference
---

# API Reference

## General structure

The API endpoint is

```
http://IP_ADDRESS:PORT + [/HTTP_ROOT] + /api/v2?cmd=$command
```

The API key can be passed as an `X-Api-Key` header (in v2.18.0 or greater) or as an `apikey` parameter. The header is preferred for security reasons.

```
http://IP_ADDRESS:PORT + [/HTTP_ROOT] + /api/v2?cmd=$command
HEADER: X-Api-Key: $apikey
```

Or

```
http://IP_ADDRESS:PORT + [/HTTP_ROOT] + /api/v2?apikey=$apikey&cmd=$command
```

Example:

```
http://localhost:8181/api/v2?cmd=get_metadata&rating_key=153037
HEADER: X-Api-Key: 66198313a092496b8a725867d2223b5f
```

Or

```
http://localhost:8181/api/v2?apikey=66198313a092496b8a725867d2223b5f&cmd=get_metadata&rating_key=153037
```

Response example (default `json`)

```
{
    "response": {
        "data": [
            {
                "loglevel": "INFO",
                "msg": "Signal 2 caught, saving and exiting...",
                "thread": "MainThread",
                "time": "22-sep-2015 01:42:56 "
            }
        ],
        "message": null,
        "result": "success"
    }
}
```

```
General optional parameters:

    out_type:   "json" or "xml"
    callback:   "pong"
    debug:      1
```

## API methods

<!-- generate-docs.py replaces this line with the API methods from _api_make_md() in plexpy/api2.py. -->
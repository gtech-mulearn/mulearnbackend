# Dashboard / User


Base path: `/api/dashboard/user/`


## Endpoint: `preferences/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `search/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `verification/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `verification/csv/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `verification/<str:link_id>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:link_id`
- Request body example (JSON):
```json
{
  "link_id": "<str:link_id>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `verification/<str:link_id>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:link_id`
- Request body example (JSON):
```json
{
  "link_id": "<str:link_id>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `organization/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `organization/list/`
- Brief: Retrieval/list endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `info/`
- `GET /api/v1/dashboard/user/info/`: the signed-in user's info.
- Request body: none.
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": { "general": [] },
  "response": {
    "muid": "jane-doe@mulearn",
    "full_name": "Jane Doe",
    "email": "jane@example.com",
    "mobile": null,
    "gender": null,
    "dob": null,
    "exist_in_guild": false,
    "joined": "2026-12-14 10:00:00+00:00",
    "roles": ["Mentor"],
    "profile_pic": null,
    "dynamic_type": [],
    "user_domains": [],
    "user_endgoals": [],
    "interested_in_work": false,
    "interested_in_gig_work": false,
    "company": null,
    "preferred_mentor_tier": "IG_MENTOR"
  }
}
```
- `preferred_mentor_tier`: the mentor type picked at signup: `"IG_MENTOR"`, `"COMPANY_MENTOR"` or `null` (not a mentor signup, signed up before this field existed, or no settings row). It is a preference used to pre-fill the mentor application, **not** a tier the user holds; the held tiers come from `GET /api/v1/dashboard/mentor/status/`. Never `"CAMPUS_MENTOR"`.


## Endpoint: `forgot-password/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `reset-password/verify-token/<str:token>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:token`
- Request body example (JSON):
```json
{
  "token": "<str:token>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `reset-password/<str:token>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:token`
- Request body example (JSON):
```json
{
  "token": "<str:token>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `profile/update/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `csv/`
- Brief: Collection endpoint.
- Request body example (JSON):
```json
{
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `<str:user_id>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:user_id`
- Request body example (JSON):
```json
{
  "user_id": "<str:user_id>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `<str:user_id>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:user_id`
- Request body example (JSON):
```json
{
  "user_id": "<str:user_id>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


## Endpoint: `<str:user_id>/`
- Brief: Resource-specific endpoint (path param).
- Path params:
  - `str:user_id`
- Request body example (JSON):
```json
{
  "user_id": "<str:user_id>",
  "field1": "value1",
  "field2": "value2"
}
```
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": {
    "general": [
      "Success"
    ]
  },
  "response": {
    "data": "..."
  }
}
```


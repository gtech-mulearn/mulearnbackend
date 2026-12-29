# Leaderboard


Base path: `/api/leaderboard/`


## Endpoint: `students/`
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


## Endpoint: `students-monthly/`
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


## Endpoint: `college/`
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


## Endpoint: `college-monthly/`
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


## Endpoint: `wadhwani-college/`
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


## Endpoint: `wadhwani-zonal/`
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



## Endpoint: `campus-score/`
- Brief: Colleges ranked by Campus Score. Public, `GET` only, no request body.
- Formula: `student karma / 1000 x 0.60 + 50 x LC + 100 x Mument + 200 x IP + 100 x CVP`.
- Student: verified, non-alumni, non-suspended college member with an active, verified Student role.
- Karma: approved task karma plus intern karma. Points: awards that have not been revoked.
- Periods are IST calendar months and years. A revoked award leaves the month it was awarded in.
- Only colleges with a score above 0 are listed. Ties go to the college with more campus points, then by id.
- Results are cached for up to 15 minutes. Approve and revoke clear the affected periods.

| Query parameter | Description |
|---|---|
| `year` | Calendar year. Omit for the overall board. |
| `month` | 1 to 12. Needs `year`. |
| `pageIndex` | Page number, starting at 1. |
| `perPage` | Rows per page (default 10). |
| `search` | Part of a college title or code. `rank` stays the position on the full board. |

Without `pageIndex`, `perPage` and `search`, `response` is the top 20 as a list.
With any of them, it is `{"data": [...], "pagination": {...}}`.

- Request: `GET /api/v1/leaderboard/campus-score/?year=2027&month=1&pageIndex=1&perPage=10`
- Response example (success):
```json
{
  "hasError": false,
  "statusCode": 200,
  "message": { "general": [] },
  "response": {
    "data": [
      {
        "rank": 1,
        "id": "org-uuid",
        "code": "ABC",
        "title": "ABC College",
        "student_karma": 400000,
        "karma_score": 240.0,
        "lc_count": 6,
        "mument_count": 2,
        "ip_count": 1,
        "cvp_count": 3,
        "campus_points": 1000,
        "total_score": 1240.0
      }
    ],
    "pagination": {
      "count": 1,
      "totalPages": 1,
      "isNext": false,
      "isPrev": false,
      "nextPage": null
    }
  }
}
```
- Errors (HTTP 400, in `message.general`): `month needs year`, `year and month must be numbers`,
  `month must be between 1 and 12`, `no data for this period`.

### Setup
1. Apply the complete Campus Score schema from `db-scripts` before restarting the app or running the backfill. It adds:
   - the tables `campus_cvp_task`, `campus_program`, `campus_mument`, `campus_submission`, `campus_submission_ig_link`, `campus_submission_user_link`, `campus_points_ledger` and `campus_monthly_karma`
   - the column `organization.cached_student_karma`
   - the `impact_project` columns `org_id`, `problem_statement`, `project_type`, `work_summary`, `beneficiaries`, `beneficiary_count` and `reach`
   - the `impact_project_user_link` columns `user_type` and `contribution_type`
   - the `system_action_log.action_type` values `CAMPUS_SUB_SUBMIT`, `CAMPUS_SUB_REVIEW`, `CAMPUS_POINTS_REVERSE` and `CVP_TASK_MANAGE`
2. Restart the app, Celery worker and Celery beat.
3. Run `python manage.py backfill_campus_karma` once. `--from YYYY-MM` fills karma from an earlier month.

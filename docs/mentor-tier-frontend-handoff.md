# Mentor type from signup: frontend handoff

An applicant can now load their own application from the backend (sections 4 and 5), so it can be seen and edited until an admin decides, on any device. The backend also stores the mentor type picked at signup and returns it from the user-info API. The "Apply to Become a Mentor" form can reuse it, so the `mentor_tier: This field is required` 400 goes away, and you no longer depend on URL params that are lost when the dashboard is opened directly.

## The contract

| | |
|---|---|
| Field name | `preferred_mentor_tier` |
| Values | `"IG_MENTOR"`, `"COMPANY_MENTOR"`. These are exactly what `mentor_tier` takes on `/dashboard/mentor/register/`, so pass them through unchanged. |
| Send it | `POST /api/v1/register/` → inside `user` |
| Read it | `GET /api/v1/dashboard/user/info/` → `response.preferred_mentor_tier` (`null` when not set) |
| Campus Mentor | Not a self-service option anywhere. A Campus Lead nominates campus mentors (or an admin assigns them). |

### 1. Signup: `POST /api/v1/register/`

```json
{
  "user": {
    "full_name": "Jane Doe",
    "email": "jane@example.com",
    "password": "********",
    "role": "<Mentor role id>",
    "preferred_mentor_tier": "IG_MENTOR"
  }
}
```

- Optional. Leave it out (or send `null` / `""`) when there is no choice.
- **Only with the Mentor role.** Send it for mentor signups only.
- Values are exact and case-sensitive. Send the code, not the label: `"IG_MENTOR"`, never `"IG Mentor"` or `"ig_mentor"`.
- Google signup (`tempToken`) takes it the same way, inside `user`.

Errors (400, under `message.user.preferred_mentor_tier`):

| Sent | Message |
|---|---|
| `"CAMPUS_MENTOR"` | `Campus Mentor is assigned by your Campus Lead and can't be chosen here.` |
| A tier with a non-Mentor role, or with no role | `Only mentors can choose a mentor type.` |
| Anything else (`"MENTOR"`, a label, wrong case) | `"<value>" is not a valid choice. Use one of: IG_MENTOR, COMPANY_MENTOR.` |

### 2. Read it back: `GET /api/v1/dashboard/user/info/`

```json
{
  "response": {
    "muid": "jane-doe@mulearn",
    "roles": ["Mentor"],
    "preferred_mentor_tier": "IG_MENTOR"
  }
}
```

`null` means: not a mentor signup, signed up before this release, or an admin made them a mentor.

**It is the signup choice, not a held tier.** If an admin later assigns this user `COMPANY_MENTOR`, the value still says `IG_MENTOR`. For "what tier is this mentor / is it approved", use `GET /api/v1/dashboard/mentor/status/`, never this field.

### 3. Apply: `POST /api/v1/dashboard/mentor/register/`

- Keep sending `mentor_tier` (from the form, pre-filled from `preferred_mentor_tier`).
- If you leave `mentor_tier` out (or send `null` / `""`), the backend uses the stored preference. With no stored preference you get the old `mentor_tier: This field is required.` 400.
- A `mentor_tier` you send always wins, and it does not change the stored preference.
- `COMPANY_MENTOR` still needs `org`, even when the tier came from the preference. Without it: `Organization is required for this mentor tier.`
- `CAMPUS_MENTOR` → 400 `mentor_tier: Campus Mentor is assigned by your Campus Lead and can't be applied for.`

### 4. See your own application: `GET /api/v1/dashboard/mentor/register/` (new)

This is what the edit and reapply forms should load from. Until now there was no endpoint for it:
- `/mentor/profile/` refuses applicants (it needs a *verified* Mentor role, which they only get on approval), so it returned 403.
- The form fell back to a copy saved in the browser, which is empty on another browser or device and after clearing site data.

- Any signed-in user can call it. It only ever returns the caller's own applications.
- **Without `?id`:**
  - The newest `PENDING` application, including an approved mentor's pending change request.
  - Otherwise the newest application, if it is `REJECTED`.
  - Otherwise a 404.
- **With `?id=<application id>`:** that application, in any status, if it's theirs. Use this with the `id` from `GET /mentor/status/`.

```json
{
  "response": {
    "id": "application-uuid",
    "status": "PENDING",
    "editable": true,
    "rejection_reason": null,
    "mentor_tier": "COMPANY_MENTOR",
    "org": "org-uuid",
    "company": "Acme Corp",
    "reason": "I want to give back.",
    "preferred_ig_ids": ["ig-uuid"],
    "about": "Software engineer ...",
    "expertise": "Python, Django, SQL",
    "hours": "2-5",
    "linkedin": "https://www.linkedin.com/in/me",
    "created_at": "...",
    "updated_at": "..."
  }
}
```

The field names already match `MentorApplication` in `features/mentor/onboarding/schemas`, so the response can be passed straight in as the form's `existing`.

- `editable`: `true` while `PENDING` or `REJECTED`. When it's `false`, show the application read-only.
- `rejection_reason`: the admin's note when `REJECTED`. Show it above the form.
- `expertise` is a comma-separated string. The form already splits it.
- **Not found** comes back as HTTP 400 with `"statusCode": 404` in the body (the usual `CustomResponse` failure shape), message `No mentor application found for your account.` Treat that as "no application".

### 5. Edit or resubmit: `PATCH /api/v1/dashboard/mentor/register/`

- Send `id` plus the changed fields. The response now has **the same shape as the GET above**, so you can put it straight into the query cache.
- `PENDING`: the edit is saved. Message: `Mentor application updated successfully.`
- `REJECTED`: the application is resubmitted and becomes `PENDING` again (rejection note cleared). Message: `Mentor registration updated and resubmitted successfully.`
- Refused (400, `message.general`):

| Case | Message |
|---|---|
| `id` missing | `Mentor application ID ('id') is required for an update.` |
| Already approved (e.g. the admin approved it while the user was editing) | `Your mentor application is already approved. Please use the profile endpoint to update your details.` |
| Revoked or any other closed status | `This mentor application can no longer be edited. Please submit a new application.` |
| Editing or resubmitting while another application of the same tier (same org for Company) is pending | `You already have a pending … application …` |
| Not theirs / unknown id | body `statusCode: 404` |

- An approved application of the same tier never blocks an edit. A rejected IG or company change request can be fixed and resubmitted from the same form, while the mentor keeps their current approval until the new one is approved.
- Changing an application to `CAMPUS_MENTOR` → 400 `mentor_tier: Campus Mentor is assigned by your Campus Lead and can't be applied for.`
- Resubmitting an old self-applied Campus application → same 400.
- A Campus application the Campus Lead (or an admin) created stays editable as before.
- An admin decision made at the same moment as an edit is never lost. If the approval lands first, the edit gets the "already approved" message: refetch `/mentor/status/` and show the approved state.

## What to change in the dashboard

1. **`register-client.tsx`:**
   - Work out the tier (`isFreelancer || mentorType === "ig"` → `IG_MENTOR`, else `COMPANY_MENTOR`) **before** `register.mutateAsync` (today it is worked out after).
   - Send it as `user.preferred_mentor_tier`, for the mentor role only.
2. **Mentor home / `MentorOnboardingForm`:**
   - Pre-fill `mentor_tier` from `user/info` `preferred_mentor_tier`.
   - Prefill order: existing application (from `GET /mentor/register/`, item 6) → **user info** → URL param.
3. **Tier dropdown:** show it only when the pre-filled value is empty (users who signed up before this release, or admin-made mentors applying for another tier). Offer only IG Mentor and Company Mentor.
4. **Remove "Campus Mentor"** from every self-service tier option. This includes the label normalisation (`"Campus Mentor" → "CAMPUS_MENTOR"`) in `mentor-onboarding-form.tsx`.
5. **Don't label a user's tier from `preferred_mentor_tier`.** Use the mentor status/application data for that.
6. **Load the edit and reapply forms from `GET /mentor/register/`:**
   - In `mentor-home.tsx`, the "pending" (modify application) and "rejected" states currently pass `useMentorProfile()` as `existing`. That call 403s for applicants. Add a hook for `GET /mentor/register/`, passing `?id=` for the pending application when you know it, and pass its result as `existing` instead.
   - Wait for it to load before rendering the form: `useForm` reads `defaultValues` only once.
   - Show `rejection_reason` from it in the rejected banner.
   - If `editable` is `false`, show the details read-only.
7. **Stop relying on the browser copy (`lastSubmitted`, key `mentor-onboarding-draft`):**
   - It's per-browser, so it's empty on another device.
   - It isn't tied to an account and survives logout, so on a shared computer the next user sees the previous user's application.
   - With item 6 it's no longer needed for prefill. Either remove it, or key it by user id and clear it on logout. Keep the in-progress `draft` only if it's also keyed by user.
8. **After a successful PATCH**, update the cached GET result and `/mentor/status/` from the response, or invalidate them. On the "already approved" error, refetch `/mentor/status/`.

## Release order

**The backend must be live before the dashboard sends the new field.** The old backend rejects unknown signup fields, so a dashboard that sends `preferred_mentor_tier` to an old backend gets `400 preferred_mentor_tier: Unknown field.` and signup fails.

The other order is safe: the new backend works with the current dashboard, because the field is optional.

## Not covered here

For a **first** application, the Company Mentor **organization** pre-fill still travels only in URL params (`mentor_org_id`), so it is lost when the dashboard is opened directly. Once an application exists, `GET /mentor/register/` returns its `org` and `company`, so editing and reapplying are covered. The org is already saved at signup as the user's organization link; if needed, a follow-up can expose it for the first application too.

# Mentor type from signup: frontend handoff

The backend now stores the mentor type picked at signup and returns it from the user-info API. The "Apply to Become a Mentor" form can reuse it, so the `mentor_tier: This field is required` 400 goes away, and you no longer depend on URL params that are lost when the dashboard is opened directly.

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

`PATCH /api/v1/dashboard/mentor/register/` (edit or resubmit):
- Changing an application to `CAMPUS_MENTOR` → same 400.
- Resubmitting an old self-applied Campus application → same 400.
- A Campus application the Campus Lead (or an admin) created stays editable as before.

## What to change in the dashboard

1. **`register-client.tsx`:**
   - Work out the tier (`isFreelancer || mentorType === "ig"` → `IG_MENTOR`, else `COMPANY_MENTOR`) **before** `register.mutateAsync` (today it is worked out after).
   - Send it as `user.preferred_mentor_tier`, for the mentor role only.
2. **Mentor home / `MentorOnboardingForm`:**
   - Pre-fill `mentor_tier` from `user/info` `preferred_mentor_tier`.
   - Keep the order: existing application → last submitted → **user info** → URL param / draft.
3. **Tier dropdown:** show it only when the pre-filled value is empty (users who signed up before this release, or admin-made mentors applying for another tier). Offer only IG Mentor and Company Mentor.
4. **Remove "Campus Mentor"** from every self-service tier option. This includes the label normalisation (`"Campus Mentor" → "CAMPUS_MENTOR"`) in `mentor-onboarding-form.tsx`.
5. **Don't label a user's tier from `preferred_mentor_tier`.** Use the mentor status/application data for that.

## Release order

**The backend must be live before the dashboard sends the new field.** The old backend rejects unknown signup fields, so a dashboard that sends `preferred_mentor_tier` to an old backend gets `400 preferred_mentor_tier: Unknown field.` and signup fails.

The other order is safe: the new backend works with the current dashboard, because the field is optional.

## Not covered here

The Company Mentor **organization** pre-fill still travels only in URL params (`mentor_org_id`), so it is lost the same way when the dashboard is opened directly. The org is already saved at signup as the user's organization link. If needed, a follow-up can expose it the same way.

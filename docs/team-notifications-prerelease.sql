-- Run on production by someone with access before deploying; verify real team members first.
-- Read-only. Lists Admins whose role link the new check refuses (verified = 0 or is_active = 0): they lose announcement and push admin access.
-- Everyone else needs the Push Notifications capability (Dynamic Management), granted by an Admin.
SELECT u.muid,
       u.full_name,
       r.title AS role_title,
       url.verified,
       url.is_active,
       url.created_at
FROM user_role_link AS url
JOIN `user` AS u ON u.id = url.user_id
JOIN role AS r ON r.id = url.role_id
WHERE BINARY r.title = 'Admins'
  AND (url.verified = 0 OR url.is_active = 0)
ORDER BY r.title, u.full_name;

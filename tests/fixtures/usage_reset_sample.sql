UPDATE usage_counts
SET count = 0
WHERE id = (SELECT id FROM usage_counts WHERE user_id = (SELECT id FROM users WHERE email = LOWER('noexist-poc-20260720@example.com') AND biz_type = 1) ORDER BY period_start DESC LIMIT 1)
  AND user_id = (SELECT id FROM users WHERE email = LOWER('noexist-poc-20260720@example.com') AND biz_type = 1);

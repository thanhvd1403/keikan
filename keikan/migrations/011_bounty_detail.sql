-- 011_bounty_detail.sql
--
-- Recon already records bounty_source / bounty_max_usd on targets. Bounty detail is
-- the human-readable programme information (platform, URL, scope, reward range,
-- verification date) the recon agent fills when the repository has a bounty. It is
-- optional: NULL means either "not explored yet" or "no bounty"; the presence of
-- bounty_source is what marks a bounty and shows the tag.

ALTER TABLE targets ADD COLUMN bounty_detail TEXT;

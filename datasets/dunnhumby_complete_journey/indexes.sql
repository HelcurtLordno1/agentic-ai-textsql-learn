-- Nonunique indexes: no inferred uniqueness or synthetic row deletion.
CREATE INDEX idx_campaign_household ON campaign_table(household_key, CAMPAIGN);
CREATE INDEX idx_coupon_upc_campaign ON coupon(COUPON_UPC, CAMPAIGN);
CREATE INDEX idx_coupon_product ON coupon(PRODUCT_ID);
CREATE INDEX idx_redempt_household_day ON coupon_redempt(household_key, DAY);
CREATE INDEX idx_redempt_upc_campaign ON coupon_redempt(COUPON_UPC, CAMPAIGN);
CREATE INDEX idx_transaction_household_day ON transaction_data(household_key, DAY);
CREATE INDEX idx_transaction_product_store_week ON transaction_data(PRODUCT_ID, STORE_ID, WEEK_NO);
CREATE INDEX idx_causal_product_store_week ON causal_data(PRODUCT_ID, STORE_ID, WEEK_NO);

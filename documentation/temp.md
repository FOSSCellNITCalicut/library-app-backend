
curl -G "http://4.240.109.33:7001/api/v1/patrons" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Accept: application/json" \
  --data-urlencode "userid=B240119CS" \
  --data-urlencode "_match=exact"

give a reponse as follows.

[{"address":"","address2":"","altaddress_address":"","altaddress_address2":"","altaddress_city":"","altaddress_country":"","altaddress_email":"","altaddress_notes":"","altaddress_phone":"","altaddress_postal_code":"","altaddress_state":"","altaddress_street_number":"","altaddress_street_type":null,"altcontact_address":"","altcontact_address2":"","altcontact_city":"","altcontact_country":"","altcontact_firstname":"","altcontact_phone":"","altcontact_postal_code":"","altcontact_state":"","altcontact_surname":"","anonymized":false,"autorenew_checkouts":true,"cardnumber":"102","category_id":"ST","check_previous_checkout":"inherit","city":"","country":"","date_enrolled":"2026-12-07","date_of_birth":null,"date_renewed":null,"email":"","expired":false,"expiry_date":"2035-03-07","fax":"","firstname":"","gender":"","incorrect_address":false,"initials":"","lang":"default","last_seen":null,"library_id":"LIB","login_attempts":0,"middle_name":"","mobile":"","opac_notes":"","other_name":"","overdrive_auth_token":null,"patron_card_lost":false,"patron_id":56,"phone":"","postal_code":"","preferred_name":"","primary_contact_method":"","privacy":1,"privacy_guarantor_checkouts":false,"privacy_guarantor_fines":false,"pronouns":"","protected":false,"relationship_type":null,"restricted":false,"secondary_email":"","secondary_phone":"","self_renewal_available":false,"sms_number":null,"sms_provider_id":null,"staff_notes":"","state":"","statistics_1":"","statistics_2":"","street_number":"","street_type":null,"surname":"Adarsh","title":"","updated_on":"2026-12-14T07:38:49+00:00","userid":"B240119CS"}]


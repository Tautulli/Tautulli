---
title: 3rd Party APIs Guide
sidebar_label: 3rd Party APIs
sidebar_position: 10
---

# 3rd Party APIs Guide

Tautulli can use third-party APIs for some features, such as image hosting for notification posters. Follow the instructions for each service below.

## Imgur

Note: Imgur no longer allows registering new applications. Previously registered applications still appear to be working for now.

<details>
<summary>Legacy Instructions</summary>

1. Sign up for an [Imgur account](https://imgur.com/register). Make sure to verify the account.
1. Register a [new application](https://api.imgur.com/oauth2/addclient).
1. Enter an **Application Name**, **Email**, **Description**, and select the option "*OAuth 2 authorization without a callback URL*", then click "*Submit*".
1. Copy the **Client ID** and fill in the Tautulli setting.
</details>

## Cloudinary

1. Sign up for a [Cloudinary account](https://cloudinary.com/users/register_free). Make sure to verify the account.
1. From the Cloudinary dashboard, copy the **Cloud Name** and fill in the Tautulli setting.
1. Go to Settings > API Keys, copy the **API Key** and **API Secret**, and fill in the Tautulli settings.

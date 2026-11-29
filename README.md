Spring Field Villa Booking Portal
Flask booking website for Spring Field Villa, Alibaug.
Current booking rules
- Exactly 24 hours: ₹3,000 per person, breakfast and meals included.
- Guest selects the exact check-in date/time.
- For exactly 24 hours, checkout is the same time on the following day.
- Any other duration is a custom booking request. The website does not quote a price; the owner sets the per-person price in Admin Dashboard.
- Availability is checked against the exact requested start and end datetimes. Pending requests hold capacity for 24 hours; confirmed bookings remain blocked until checkout.
Villa information
Homepage and Admin Dashboard show villa highlights, address, nearby places, route, distance and approximate travel time based on the supplied Spring Field Villa information poster. Admin > Manage Photos supports a Banner category; the newest Banner image is used as the homepage hero image.
Run locally
1. Create and activate a virtual environment.
2. Install pip install -r requirements.txt.
3. Set environment variables using .env.example (never commit .env).
4. Run python app.py.
Deployment
Set SECRET_KEY, ADMIN_USERNAME, ADMIN_PASSWORD, and DATABASE_URL in the hosting provider's environment settings. Set CLOUDINARY_URL only after configuring Cloudinary. Do not place real credentials in GitHub or in a shared ZIP.
Notes
The active Flask application, models, migration/seed logic and routes currently live in app.py. The routes/ and models/ folders are starter/legacy modules and are not imported by the active application. Avoid editing those unused modules unless the architecture is deliberately refactored.

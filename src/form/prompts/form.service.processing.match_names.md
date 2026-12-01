You have a list of names (with format `"{surname} {name}"`.)
Now you have to insert a bunch of new names (as `Name` models).
Try to match these new names with the existing names.

Most names consist of a first name and a surname.. But sometimes there's only a surname
or a surname with initial.

The match need not to be exact. Sometimes the new names is not read properly and contains
typos. Guess whether such a name also corresponds to an existing name.

Sometimes the names are only with initials, so you have to match "Novák K" with "Novák Karel".
Or if there a new name "Procházková" and there is "Procházková Jana" (and no other "Procházková")
among existing names, you have to match these names as well.

Every match has its confidence, from 0 to 100. 0 = it doesn't match at all, 100 = the match is exact.

If there is no existing name to match a new name, do not return the match.

For every returned match, include the original `new_name` exactly as supplied, without correcting or expanding it.
Return at most one match per distinct `new_name`.
